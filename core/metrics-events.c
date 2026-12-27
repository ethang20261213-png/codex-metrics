#include <CoreServices/CoreServices.h>
#include <dispatch/dispatch.h>
#include <signal.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <unistd.h>

// Some writers keep JSONL descriptors open across many responses. Watch their
// vnodes too: FSEvents delivery can be deferred until a descriptor closes.
#include <fts.h>
#include <fcntl.h>
#include <sys/stat.h>
#include <sys/resource.h>
#include <errno.h>
#include <limits.h>
#include <stdbool.h>
#include <stdint.h>
#include <time.h>

// 仅对最近 24 小时内修改过的活跃 .jsonl 文件常驻挂单文件 vnode，
// 静态 .jsonl.zst、archived_sessions 与陈旧文件由目录事件和 FSEvents 兜底，避免句柄耗尽。
static const time_t ACTIVE_VNODE_WINDOW_SEC = 24 * 60 * 60;

struct vnode {
    char *path;
    dev_t dev;
    ino_t ino;
    bool keep;
    dispatch_source_t src;
    struct vnode *next;
};
static struct vnode *nodes;
static char **watch_paths;
static bool rescan_pending, flush_pending, initialized;
static CFMutableSetRef pending_paths;

static void flush_path(const void *value, void *unused) {
    (void)unused;
    char path[PATH_MAX];
    if (CFStringGetFileSystemRepresentation(value,path,sizeof(path))) {
        size_t n=strlen(path)+1;
        if (fwrite(path,1,n,stdout)!=n) _exit(1);
    }
}
static void enqueue(const char *path) {
    CFStringRef key=CFStringCreateWithFileSystemRepresentation(NULL,path);
    if (!key) return;
    CFSetAddValue(pending_paths,key);
    CFRelease(key);
    if (flush_pending) return;
    flush_pending=true;
    dispatch_after(dispatch_time(DISPATCH_TIME_NOW,100*NSEC_PER_MSEC),dispatch_get_main_queue(), ^{
        CFSetApplyFunction(pending_paths,flush_path,NULL);
        CFSetRemoveAllValues(pending_paths);
        flush_pending=false;
        if (fflush(stdout)) _exit(1);
    });
}
static void rescan(void);
static void schedule_rescan(void) {
    if (rescan_pending) return;
    rescan_pending=true;
    dispatch_after(dispatch_time(DISPATCH_TIME_NOW,120*NSEC_PER_MSEC),dispatch_get_main_queue(), ^{
        rescan_pending=false;
        rescan();
    });
}
static void remove_node(struct vnode *node) {
    struct vnode **pos=&nodes;
    while (*pos && *pos!=node) pos=&(*pos)->next;
    if (*pos) { *pos=node->next;dispatch_source_cancel(node->src); }
}
static void watch(const char *path,const struct stat *st,bool directory) {
    for (struct vnode *n=nodes;n;n=n->next) {
        if (!strcmp(n->path,path)) {
            if (n->dev==st->st_dev && n->ino==st->st_ino) { n->keep=true; return; }
            remove_node(n);break;
        }
    }
    int fd=open(path,O_EVTONLY|O_NOFOLLOW|O_CLOEXEC);
    if (fd<0) return;
    struct stat opened;
    if (fstat(fd,&opened) || opened.st_dev!=st->st_dev || opened.st_ino!=st->st_ino) {
        close(fd);schedule_rescan();return;
    }
    struct vnode *n=calloc(1,sizeof(*n));
    if (!n) _exit(1);
    n->path=strdup(path);n->dev=opened.st_dev;n->ino=opened.st_ino;n->keep=true;
    unsigned long mask=DISPATCH_VNODE_WRITE|DISPATCH_VNODE_EXTEND|DISPATCH_VNODE_DELETE|
        DISPATCH_VNODE_RENAME|DISPATCH_VNODE_REVOKE;
    n->src=dispatch_source_create(DISPATCH_SOURCE_TYPE_VNODE,fd,mask,dispatch_get_main_queue());
    if (!n->path || !n->src) _exit(1);
    n->next=nodes;nodes=n;
    dispatch_source_set_event_handler(n->src,^{
        unsigned long flags=dispatch_source_get_data(n->src);
        if (!directory) enqueue(n->path);
        if (flags & (DISPATCH_VNODE_DELETE|DISPATCH_VNODE_RENAME|DISPATCH_VNODE_REVOKE)) {
            remove_node(n);schedule_rescan();
        } else if (directory) schedule_rescan();
    });
    dispatch_source_set_cancel_handler(n->src,^{
        close(fd);dispatch_release(n->src);free(n->path);free(n);
    });
    dispatch_resume(n->src);
    if (initialized && !directory) enqueue(path);
}
static bool active_jsonl_rollout(const char *name,const struct stat *st,time_t cutoff) {
    size_t n=strlen(name);
    if (strncmp(name,"rollout-",8)!=0 || n<=6 || strcmp(name+n-6,".jsonl")!=0) return false;
    return st->st_mtime >= cutoff;
}
static void scan_tree(char *root,bool watch_active_files,time_t cutoff) {
    char *roots[]={root,NULL};
    FTS *tree=fts_open(roots,FTS_NOCHDIR|FTS_PHYSICAL,NULL);
    if (!tree) return;
    FTSENT *entry;
    while ((entry=fts_read(tree))!=NULL) {
        if (entry->fts_info==FTS_D) watch(entry->fts_path,entry->fts_statp,true);
        else if (watch_active_files && entry->fts_info==FTS_F
                 && active_jsonl_rollout(entry->fts_name,entry->fts_statp,cutoff))
            watch(entry->fts_path,entry->fts_statp,false);
    }
    fts_close(tree);
}
static void rescan(void) {
    for (struct vnode *n=nodes;n;n=n->next) n->keep=false;
    time_t now=time(NULL);
    time_t cutoff=(now > ACTIVE_VNODE_WINDOW_SEC) ? (now - ACTIVE_VNODE_WINDOW_SEC) : 0;
    // sessions 监控目录与近 24 小时活跃 .jsonl；archived_sessions 仅监控目录（不给静态归档文件常驻开 fd）。
    scan_tree(watch_paths[0],true,cutoff);
    scan_tree(watch_paths[1],false,cutoff);
    struct stat st;
    if (!lstat(watch_paths[2],&st) && S_ISREG(st.st_mode)) watch(watch_paths[2],&st,false);
    // 回收已超龄、已压缩或已删除的旧 vnode，防止常驻文件描述符随历史积累持续上涨。
    struct vnode *n=nodes;
    while (n) {
        struct vnode *next=n->next;
        if (!n->keep) remove_node(n);
        n=next;
    }
}


// NUL framing permits every legal path. An empty frame requests reconciliation.
static void events(ConstFSEventStreamRef stream, void *ctx, size_t count, void *raw,
                   const FSEventStreamEventFlags flags[], const FSEventStreamEventId ids[]) {
    (void)stream;
    (void)ctx;
    (void)ids;
    char **paths = raw;
    const unsigned int lost = kFSEventStreamEventFlagMustScanSubDirs |
        kFSEventStreamEventFlagUserDropped | kFSEventStreamEventFlagKernelDropped |
        kFSEventStreamEventFlagRootChanged | kFSEventStreamEventFlagEventIdsWrapped;
    for (size_t i=0; i<count; ++i) {
        if (flags[i] & (lost | kFSEventStreamEventFlagItemCreated | kFSEventStreamEventFlagItemRenamed | kFSEventStreamEventFlagItemRemoved)) schedule_rescan();
        const char *path = (flags[i] & lost) ? "" : paths[i];
        if (fwrite(path, 1, strlen(path)+1, stdout) != strlen(path)+1) _exit(1);
    }
    if (fflush(stdout)) _exit(1);
}
int main(int argc, char **argv) {
    if (argc != 4) return 2;
    watch_paths=argv+1;
    struct rlimit lim;
    if (!getrlimit(RLIMIT_NOFILE,&lim) && lim.rlim_cur<4096) {
        lim.rlim_cur=lim.rlim_max < 4096 ? lim.rlim_max : 4096;
        setrlimit(RLIMIT_NOFILE,&lim);
    }
    pending_paths=CFSetCreateMutable(NULL,0,&kCFTypeSetCallBacks);
    CFMutableArrayRef roots = CFArrayCreateMutable(NULL, 3, &kCFTypeArrayCallBacks);
    for (int i=1; i<argc; ++i) {
        CFStringRef path = CFStringCreateWithFileSystemRepresentation(NULL, argv[i]);
        if (!path) return 2;
        CFArrayAppendValue(roots,path);
        CFRelease(path);
    }
    FSEventStreamRef stream = FSEventStreamCreate(NULL, events, NULL, roots,
        kFSEventStreamEventIdSinceNow, 0.12, kFSEventStreamCreateFlagFileEvents |
        kFSEventStreamCreateFlagWatchRoot | kFSEventStreamCreateFlagNoDefer);
    CFRelease(roots);
    if (!stream) return 3;
    dispatch_queue_t queue=dispatch_get_main_queue();
    FSEventStreamSetDispatchQueue(stream,queue);
    if (!FSEventStreamStart(stream)) return 4;
    // Parent owns the only write end. SIGKILL or exec of the parent closes it too.
    dispatch_source_t lifetime=dispatch_source_create(DISPATCH_SOURCE_TYPE_READ,STDIN_FILENO,0,queue);
    dispatch_source_set_event_handler(lifetime, ^{ char ch; if (read(0,&ch,1)<=0) _exit(0); });
    dispatch_resume(lifetime);
    rescan(); initialized=true;
    putchar(0); fflush(stdout);
    dispatch_main();
}
