"""仅维护附加表，保持 requests 账本原 schema 与历史记录守恒。"""
from datetime import datetime
import hashlib
import json
import re

VERSION = '2026-12-06'
COLUMNS = ('input_tokens', 'cached_input_tokens', 'reasoning_tokens', 'output_tokens', 'total_tokens')
DAILY = 'day,' + ','.join(COLUMNS) + ',requests,unpriced,cost_nanos'

# 细粒度事件类型到枚举阶段的脱敏映射（不记录任何命令参数、代码或文本内容）
ITEM_PHASES = {
    'Reasoning': 'reasoning',
    'McpToolCall': 'tool',
    'WebSearch': 'tool',
    'ImageView': 'tool',
    'CommandExecution': 'command',
    'FileChange': 'file_edit',
    'AgentMessage': 'message',
    'UserMessage': 'thinking',
}
# 可作为模型流式生成起点的条目类型与可作为步内穿插工具的条目类型
STREAM_START_ITEMS = ('Reasoning', 'AgentMessage')
TOOL_EXEC_ITEMS = ('CommandExecution', 'McpToolCall', 'WebSearch', 'ImageView', 'FileChange')
# 有效流式输出速率样本过滤阈值（>=0.1s 且 >=10 output tokens，且设 300s 上限防休眠失真）
MIN_STREAM_MS = 100
MAX_STREAM_MS = 300_000
MIN_OUTPUT_TOKENS = 10
MAX_TOOL_RATIO = 0.70
MAX_TRACKED_TOOL_INTERVALS = 16

RESPONSE_ITEM_PHASES = {
    'reasoning': ('reasoning', 'Reasoning'),
    'function_call': ('tool', 'FunctionCall'),
    'custom_tool_call': ('tool', 'ToolCall'),
    'function_call_output': ('reasoning', 'ToolOutput'),
    'custom_tool_call_output': ('reasoning', 'ToolOutput'),
}
HEAD_KEYWORDS = (
    b'"item_completed"',
    b'"task_started"',
    b'"turn_started"',
    b'"task_complete"',
    b'"turn_completed"',
    b'"turn_aborted"',
    b'"thread_settings_applied"',
    b'"token_usage_record"',
    b'"compacted"',
    b'"session_meta"',
)
RESPONSE_HEAD_MARKERS = (
    b'"reasoning"',
    b'"function_call"',
    b'"custom_tool_call"',
    b'"function_call_output"',
    b'"custom_tool_call_output"',
)


def _parse_ts(value):
    """将带时区的 ISO 时间字符串解析为 Unix 时间戳（秒）。"""
    if not isinstance(value, str):
        return None
    try:
        dt = datetime.fromisoformat(value)
        return dt.timestamp() if dt.tzinfo else None
    except (ValueError, OverflowError):
        return None


def merge_intervals(intervals, lo=None, hi=None):
    """合并重叠的时间区间（毫秒），可选裁剪至 [lo, hi]，返回 (已合并区间列表, 总毫秒数)。"""
    cleaned = []
    for pair in intervals or ():
        if not (isinstance(pair, (list, tuple)) and len(pair) == 2):
            continue
        s, e = pair[0], pair[1]
        if type(s) is not int or type(e) is not int:
            continue
        if lo is not None and s < lo:
            s = lo
        if hi is not None and e > hi:
            e = hi
        if e > s:
            cleaned.append((s, e))
    if not cleaned:
        return [], 0
    cleaned.sort()
    merged = [[cleaned[0][0], cleaned[0][1]]]
    for s, e in cleaned[1:]:
        if s <= merged[-1][1]:
            if e > merged[-1][1]:
                merged[-1][1] = e
        else:
            merged.append([s, e])
    total = sum(e - s for s, e in merged)
    return merged, total


def compute_step_stream(step_state, usage_ts_sec, rec_turn, output_tokens):
    """根据步内首个模型生成起点、穿插工具区间与入账时间戳，计算净流式生成毫秒数与工具合并毫秒数。"""
    if not isinstance(step_state, dict) or usage_ts_sec is None:
        return None
    start_ms = step_state.get('start_ms')
    if type(start_ms) is not int or start_ms <= 0:
        return None
    st_turn = step_state.get('turn')
    if st_turn and rec_turn and st_turn != rec_turn:
        return None
    if type(output_tokens) is not int or output_tokens < MIN_OUTPUT_TOKENS:
        return None
    usage_ms = int(round(usage_ts_sec * 1000))
    raw_ms = usage_ms - start_ms
    if raw_ms < MIN_STREAM_MS or raw_ms > MAX_STREAM_MS * 2:
        return None
    _, merged_tool_ms = merge_intervals(step_state.get('tools'), lo=start_ms, hi=usage_ms)
    if merged_tool_ms > raw_ms * MAX_TOOL_RATIO:
        return None
    stream_ms = raw_ms - merged_tool_ms
    if stream_ms < MIN_STREAM_MS or stream_ms > MAX_STREAM_MS:
        return None
    return stream_ms, merged_tool_ms


def _record_step_item(panel, item_type, turn_id, start_ms, end_ms):
    """在持久化 panel 状态中跟踪当前未结算模型步的流式起点与穿插工具区间。"""
    if item_type in STREAM_START_ITEMS:
        if type(start_ms) is not int or start_ms <= 0:
            return
        st = panel.get('step_stream')
        if isinstance(st, dict) and st.get('turn') == turn_id and type(st.get('start_ms')) is int:
            if start_ms < st['start_ms']:
                st['start_ms'] = start_ms
        else:
            panel['step_stream'] = {'turn': turn_id, 'start_ms': start_ms, 'tools': []}
    elif item_type in TOOL_EXEC_ITEMS:
        st = panel.get('step_stream')
        if not isinstance(st, dict) or type(st.get('start_ms')) is not int:
            return
        if st.get('turn') and turn_id and st.get('turn') != turn_id:
            return
        if type(start_ms) is not int or type(end_ms) is not int or end_ms <= start_ms:
            return
        tools = list(st.get('tools') or [])
        tools.append([start_ms, end_ms])
        merged, _ = merge_intervals(tools)
        if len(merged) > MAX_TRACKED_TOOL_INTERVALS:
            # 极端多工具场景仅保留最新区间，控制 files.state 体积
            merged = merged[-MAX_TRACKED_TOOL_INTERVALS:]
        st['tools'] = merged


def _upsert_activity(db, thread_id, session_id, turn_id, ts, phase, item_type=None,
                     duration_ms=None, step_delta=0, turn_started_ts=None):
    """按时间戳单调递增写入线程实时活动脉搏，不记录任何敏感内容。"""
    if not thread_id or ts is None:
        return
    sess = session_id or thread_id
    dur = duration_ms if (type(duration_ms) is int and 0 <= duration_ms <= 86_400_000) else None
    db.execute(
        """
        INSERT INTO thread_activity(
            thread_id, session_id, turn_id, last_event_ts, phase,
            last_item_type, last_duration_ms, step_count, turn_started_ts
        )
        VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?)
        ON CONFLICT(thread_id) DO UPDATE SET
            session_id = excluded.session_id,
            turn_id = COALESCE(excluded.turn_id, thread_activity.turn_id),
            last_event_ts = excluded.last_event_ts,
            phase = excluded.phase,
            last_item_type = COALESCE(excluded.last_item_type, thread_activity.last_item_type),
            last_duration_ms = CASE
                WHEN excluded.last_duration_ms IS NOT NULL THEN excluded.last_duration_ms
                ELSE thread_activity.last_duration_ms
            END,
            step_count = CASE
                WHEN excluded.turn_started_ts IS NOT NULL
                     AND (thread_activity.turn_id IS NULL OR excluded.turn_id IS NOT thread_activity.turn_id)
                THEN excluded.step_count
                ELSE thread_activity.step_count + excluded.step_count
            END,
            turn_started_ts = CASE
                WHEN excluded.turn_started_ts IS NOT NULL THEN excluded.turn_started_ts
                WHEN excluded.turn_id IS NOT NULL AND thread_activity.turn_id IS NOT NULL
                     AND excluded.turn_id <> thread_activity.turn_id THEN excluded.last_event_ts
                ELSE COALESCE(thread_activity.turn_started_ts, excluded.last_event_ts)
            END
        WHERE excluded.last_event_ts >= thread_activity.last_event_ts
        """,
        (thread_id, sess, turn_id, ts, phase, item_type, dur, max(0, int(step_delta)), turn_started_ts),
    )


def setup(db):
    """初始化附加表、索引及汇总触发器，兼容现有数据库。"""
    db.executescript("""
      CREATE INDEX IF NOT EXISTS files_modified ON files(modified);
      CREATE INDEX IF NOT EXISTS requests_session_ts ON requests(session_id,ts);
      CREATE INDEX IF NOT EXISTS requests_thread_ts ON requests(thread_id,ts);
      CREATE INDEX IF NOT EXISTS turns_thread_started ON turns(thread_id,started);
      CREATE INDEX IF NOT EXISTS turns_session_ended ON turns(session_id,ended);
      CREATE INDEX IF NOT EXISTS turns_active ON turns(started) WHERE status='active' AND ended IS NULL;
      CREATE INDEX IF NOT EXISTS turns_ended ON turns(ended) WHERE ended IS NOT NULL;
      CREATE TABLE IF NOT EXISTS request_estimates(
        request_key TEXT NOT NULL,version TEXT NOT NULL,root_turn_id TEXT,
        inferred_model TEXT,model_source TEXT,requested_tier TEXT,
        standard_nanos INTEGER,tier_nanos INTEGER,PRIMARY KEY(request_key,version));
      CREATE TABLE IF NOT EXISTS estimate_daily(day TEXT PRIMARY KEY,amount INTEGER NOT NULL,n INTEGER NOT NULL);
      CREATE TRIGGER IF NOT EXISTS estimate_daily_insert AFTER INSERT ON request_estimates
        WHEN NEW.tier_nanos IS NOT NULL AND NEW.version='2026-12-06' BEGIN
        INSERT INTO estimate_daily SELECT day,NEW.tier_nanos,1 FROM requests WHERE request_key=NEW.request_key
        ON CONFLICT(day) DO UPDATE SET amount=amount+excluded.amount,n=n+1; END;
      CREATE TABLE IF NOT EXISTS message_rates(
        thread_id TEXT NOT NULL,turn_id TEXT NOT NULL,item_id TEXT NOT NULL,
        ended_ms INTEGER NOT NULL,duration_ms INTEGER NOT NULL,content_tokens INTEGER NOT NULL,
        PRIMARY KEY(thread_id,turn_id,item_id));
      CREATE INDEX IF NOT EXISTS message_rates_thread_end ON message_rates(thread_id,ended_ms);
      CREATE TABLE IF NOT EXISTS compression_events(request_key TEXT PRIMARY KEY);
      CREATE TABLE IF NOT EXISTS daily_usage(day TEXT PRIMARY KEY,input_tokens INTEGER,
        cached_input_tokens INTEGER,reasoning_tokens INTEGER,output_tokens INTEGER,
        total_tokens INTEGER,requests INTEGER,unpriced INTEGER,cost_nanos INTEGER);
      CREATE TABLE IF NOT EXISTS thread_activity(
        thread_id TEXT PRIMARY KEY,
        session_id TEXT NOT NULL,
        turn_id TEXT,
        last_event_ts REAL NOT NULL,
        phase TEXT NOT NULL,
        last_item_type TEXT,
        last_duration_ms INTEGER,
        step_count INTEGER NOT NULL DEFAULT 0,
        turn_started_ts REAL
      );
      CREATE INDEX IF NOT EXISTS thread_activity_session_ts ON thread_activity(session_id, last_event_ts);
      CREATE INDEX IF NOT EXISTS thread_activity_ts ON thread_activity(last_event_ts);
      CREATE TABLE IF NOT EXISTS request_timings(
        request_key TEXT PRIMARY KEY,
        thread_id TEXT NOT NULL,
        session_id TEXT NOT NULL,
        turn_id TEXT NOT NULL,
        ts REAL NOT NULL,
        day TEXT NOT NULL,
        output_tokens INTEGER NOT NULL,
        stream_ms INTEGER NOT NULL,
        tool_ms INTEGER NOT NULL DEFAULT 0,
        sample_kind TEXT NOT NULL
      );
      CREATE INDEX IF NOT EXISTS request_timings_session_ts ON request_timings(session_id, ts);
      CREATE INDEX IF NOT EXISTS request_timings_thread_ts ON request_timings(thread_id, ts);
      CREATE INDEX IF NOT EXISTS request_timings_day_ts ON request_timings(day, ts);
      CREATE TABLE IF NOT EXISTS daily_speed_usage(
        day TEXT PRIMARY KEY,
        output_tokens INTEGER NOT NULL,
        stream_ms INTEGER NOT NULL,
        samples INTEGER NOT NULL
      );
    """)
    # 串行化首次回填与触发器创建，防止并发启动冲突
    db.execute('BEGIN IMMEDIATE')
    try:
        if not db.execute("SELECT 1 FROM sqlite_master WHERE name='daily_usage_on_insert'").fetchone():
            db.execute('DELETE FROM daily_usage')
            db.execute(
                'INSERT INTO daily_usage(' + DAILY + ') SELECT day,' +
                ','.join('SUM(' + c + ')' for c in COLUMNS) +
                ',COUNT(*),SUM(cost_nanos IS NULL),COALESCE(SUM(cost_nanos),0) FROM requests GROUP BY day'
            )
            db.execute(
                'CREATE TRIGGER daily_usage_on_insert AFTER INSERT ON requests BEGIN ' +
                'INSERT INTO daily_usage(' + DAILY + ') VALUES(NEW.day,' +
                ','.join('NEW.' + c for c in COLUMNS) +
                ',1,NEW.cost_nanos IS NULL,COALESCE(NEW.cost_nanos,0)) ON CONFLICT(day) DO UPDATE SET ' +
                ','.join(c + '=' + c + '+excluded.' + c for c in (*COLUMNS, 'requests', 'unpriced', 'cost_nanos')) + '; END'
            )
        if not db.execute("SELECT 1 FROM sqlite_master WHERE name='coverage_on_insert'").fetchone():
            db.execute("CREATE TABLE IF NOT EXISTS unpriced_daily(day TEXT PRIMARY KEY,tokens INTEGER NOT NULL)")
            db.execute(
                "INSERT OR REPLACE INTO unpriced_daily SELECT day,SUM(total_tokens) FROM requests WHERE cost_nanos IS NULL GROUP BY day"
            )
            db.execute("""CREATE TRIGGER coverage_on_insert AFTER INSERT ON requests WHEN NEW.cost_nanos IS NULL BEGIN
                INSERT INTO unpriced_daily VALUES(NEW.day,NEW.total_tokens) ON CONFLICT(day) DO UPDATE SET tokens=tokens+excluded.tokens; END""")
        has_titles = db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='thread_titles'").fetchone()
        if has_titles and not db.execute("SELECT 1 FROM sqlite_master WHERE name='daily_speed_on_insert'").fetchone():
            db.execute('DELETE FROM daily_speed_usage')
            db.execute("""
                INSERT INTO daily_speed_usage(day, output_tokens, stream_ms, samples)
                SELECT rt.day, SUM(rt.output_tokens), SUM(rt.stream_ms), COUNT(*)
                FROM request_timings rt
                LEFT JOIN thread_titles n ON n.thread_id = rt.thread_id
                WHERE COALESCE(n.is_internal, 0) = 0
                GROUP BY rt.day
            """)
            db.execute("""
                CREATE TRIGGER daily_speed_on_insert AFTER INSERT ON request_timings
                WHEN NOT EXISTS (
                    SELECT 1 FROM thread_titles n
                    WHERE n.thread_id = NEW.thread_id AND n.is_internal = 1
                )
                BEGIN
                    INSERT INTO daily_speed_usage(day, output_tokens, stream_ms, samples)
                    VALUES(NEW.day, NEW.output_tokens, NEW.stream_ms, 1)
                    ON CONFLICT(day) DO UPDATE SET
                        output_tokens = output_tokens + excluded.output_tokens,
                        stream_ms = stream_ms + excluded.stream_ms,
                        samples = samples + 1;
                END
            """)
            db.execute("""
                CREATE TRIGGER IF NOT EXISTS daily_speed_on_title_insert AFTER INSERT ON thread_titles
                WHEN NEW.is_internal = 1
                BEGIN
                    UPDATE daily_speed_usage
                    SET output_tokens = output_tokens - COALESCE((
                            SELECT SUM(rt.output_tokens) FROM request_timings rt
                            WHERE rt.thread_id = NEW.thread_id AND rt.day = daily_speed_usage.day
                        ), 0),
                        stream_ms = stream_ms - COALESCE((
                            SELECT SUM(rt.stream_ms) FROM request_timings rt
                            WHERE rt.thread_id = NEW.thread_id AND rt.day = daily_speed_usage.day
                        ), 0),
                        samples = samples - (
                            SELECT COUNT(*) FROM request_timings rt
                            WHERE rt.thread_id = NEW.thread_id AND rt.day = daily_speed_usage.day
                        )
                    WHERE day IN (SELECT DISTINCT day FROM request_timings WHERE thread_id = NEW.thread_id);
                    DELETE FROM daily_speed_usage WHERE samples <= 0;
                END
            """)
            db.execute("""
                CREATE TRIGGER IF NOT EXISTS daily_speed_on_title_mark_internal
                AFTER UPDATE OF title, automatic ON thread_titles
                WHEN OLD.is_internal = 0 AND NEW.is_internal = 1
                BEGIN
                    UPDATE daily_speed_usage
                    SET output_tokens = output_tokens - COALESCE((
                            SELECT SUM(rt.output_tokens) FROM request_timings rt
                            WHERE rt.thread_id = NEW.thread_id AND rt.day = daily_speed_usage.day
                        ), 0),
                        stream_ms = stream_ms - COALESCE((
                            SELECT SUM(rt.stream_ms) FROM request_timings rt
                            WHERE rt.thread_id = NEW.thread_id AND rt.day = daily_speed_usage.day
                        ), 0),
                        samples = samples - (
                            SELECT COUNT(*) FROM request_timings rt
                            WHERE rt.thread_id = NEW.thread_id AND rt.day = daily_speed_usage.day
                        )
                    WHERE day IN (SELECT DISTINCT day FROM request_timings WHERE thread_id = NEW.thread_id);
                    DELETE FROM daily_speed_usage WHERE samples <= 0;
                END
            """)
            db.execute("""
                CREATE TRIGGER IF NOT EXISTS daily_speed_on_title_unmark_internal
                AFTER UPDATE OF title, automatic ON thread_titles
                WHEN OLD.is_internal = 1 AND NEW.is_internal = 0
                BEGIN
                    INSERT INTO daily_speed_usage(day, output_tokens, stream_ms, samples)
                    SELECT rt.day, SUM(rt.output_tokens), SUM(rt.stream_ms), COUNT(*)
                    FROM request_timings rt
                    WHERE rt.thread_id = NEW.thread_id
                    GROUP BY rt.day
                    HAVING COUNT(*) > 0
                    ON CONFLICT(day) DO UPDATE SET
                        output_tokens = output_tokens + excluded.output_tokens,
                        stream_ms = stream_ms + excluded.stream_ms,
                        samples = samples + excluded.samples;
                END
            """)
        db.commit()
    except BaseException:
        db.rollback()
        raise


def evidence(db, panel, line, rates, counts, price, identifier, model_name):
    """增量提取价格证据、消息项速率、单步净流式耗时与细粒度实时活动脉搏。"""
    head = line[:512]
    is_response_item = b'"response_item"' in head and any(m in head for m in RESPONSE_HEAD_MARKERS)
    if not is_response_item and not any(s in head for s in HEAD_KEYWORDS):
        return
    try:
        entry = json.loads(line)
    except (ValueError, UnicodeError):
        return
    if not isinstance(entry, dict):
        return
    p = entry.get('payload')
    if not isinstance(p, dict):
        return

    kind = entry.get('type')
    event = p.get('type')
    ts = _parse_ts(entry.get('timestamp'))
    owner = panel.get('thread')
    session = panel.get('session') or owner

    if kind == 'session_meta':
        meta_thread = identifier(p.get('thread_id')) or identifier(p.get('id'))
        meta_session = identifier(p.get('session_id'))
        if meta_session and (not owner or meta_thread == owner):
            panel['session'] = meta_session
        return

    if kind == 'response_item':
        mapped = RESPONSE_ITEM_PHASES.get(event)
        if mapped and owner and ts is not None:
            phase, item_label = mapped
            _upsert_activity(db, owner, session, panel.get('setting_turn'), ts, phase, item_label, None, 0)
        return

    if kind == 'event_msg' and event == 'item_completed':
        item = p.get('item') or {}
        item_type = item.get('type') if isinstance(item, dict) else None
        start = p.get('started_at_ms')
        end = p.get('completed_at_ms')
        dur = (end - start) if (type(start) is int and type(end) is int and end > start) else None
        tokens = p.get('content_token_count')
        turn_id = identifier(p.get('turn_id'))
        effective_turn = turn_id or panel.get('setting_turn')
        if owner and p.get('thread_id') == owner:
            # 保留原有 AgentMessage 速率证据表写入
            if (item_type == 'AgentMessage' and turn_id
                    and isinstance(item.get('id'), str) and len(item['id']) <= 128
                    and dur is not None and type(tokens) is int and 0 <= tokens <= 10**13):
                db.execute(
                    'INSERT OR IGNORE INTO message_rates VALUES(?,?,?,?,?,?)',
                    (owner, p['turn_id'], item['id'], end, dur, tokens),
                )
            # 跟踪未结算模型步的流式起点与步内穿插工具区间
            if item_type:
                _record_step_item(panel, item_type, effective_turn, start, end)
            # 更新实时活动脉搏表
            phase = ITEM_PHASES.get(item_type)
            if phase and ts is not None:
                _upsert_activity(db, owner, session, effective_turn, ts, phase, item_type, dur, 1)
        return

    if kind == 'event_msg' and event in ('turn_started', 'task_started'):
        turn_id = identifier(p.get('turn_id'))
        panel['setting_turn'] = turn_id
        panel.pop('pricing_settings', None)
        panel.pop('step_stream', None)
        if owner and ts is not None:
            _upsert_activity(db, owner, session, turn_id, ts, 'thinking', 'TurnStarted', None, 0, turn_started_ts=ts)
        return

    if kind == 'event_msg' and event in ('turn_completed', 'task_complete', 'turn_aborted'):
        turn_id = identifier(p.get('turn_id')) or panel.get('setting_turn')
        panel.pop('step_stream', None)
        if owner and ts is not None:
            phase = 'aborted' if event == 'turn_aborted' else 'completed'
            _upsert_activity(db, owner, session, turn_id, ts, phase, event, None, 0)
        return

    if kind == 'event_msg' and event == 'thread_settings_applied' and owner and p.get('thread_id') == owner:
        info = p.get('thread_settings')
        if isinstance(info, dict):
            panel['pricing_settings'] = [
                model_name(info.get('model')),
                info.get('service_tier') if info.get('service_tier') in ('priority', 'fast', 'default', 'standard', 'ultrafast') else None,
            ]
        return

    if kind in ('compacted', 'token_usage_record'):
        rid = p.get('compaction_response_id' if kind == 'compacted' else 'response_id')
        if not isinstance(rid, str) or not re.fullmatch(r'(?:resp_[A-Za-z0-9_-]{1,128}|[a-fA-F0-9-]{36})', rid):
            return
        key = 'response:' + hashlib.sha256(rid.encode()).hexdigest()
        if kind == 'compacted':
            db.execute('INSERT OR IGNORE INTO compression_events VALUES(?)', (key,))
            return
        rec_session = identifier(p.get('session_id'))
        if rec_session and owner and p.get('thread_id') == owner:
            panel['session'] = rec_session
            session = rec_session
        rec_turn = identifier(p.get('turn_id'))
        if owner and p.get('thread_id') == owner and ts is not None:
            _upsert_activity(db, owner, session, rec_turn or panel.get('setting_turn'), ts, 'usage_recorded', 'TokenUsage', None, 0)
        if not owner or p.get('thread_id') != owner:
            return
        # 无论是否命中有效样本，本步结算后立刻清空 step_stream，避免跨步串扰
        step_state = panel.pop('step_stream', None)
        usage = counts(p.get('usage'))
        if not usage or not any(usage):
            return
        setting, tier = (panel.get('pricing_settings') or (None, None)) if panel.get('setting_turn') == p.get('turn_id') else (None, None)
        raw = model_name(p.get('model'))
        stored = db.execute('SELECT model, day, output_tokens, thread_id, session_id, turn_id FROM requests WHERE request_key=?', (key,)).fetchone()
        if stored is None:
            return
        # 写入有效单步流式耗时样本（仅写入附加表 request_timings）
        timing = compute_step_stream(step_state, ts, rec_turn or stored[5], stored[2])
        if timing is not None:
            stream_ms, tool_ms = timing
            db.execute(
                'INSERT OR IGNORE INTO request_timings VALUES(?,?,?,?,?,?,?,?,?,?)',
                (key, stored[3], stored[4], stored[5], ts, stored[1], stored[2], stream_ms, tool_ms, 'stream'),
            )
        established = raw or stored[0]
        model = established or setting
        standard, _ = price(model, usage, rates)
        tier_cost = standard if tier in ('default', 'standard') else None
        rate = rates.get(model) or {}
        if tier in ('fast', 'priority') and standard is not None and rate.get('fast_multiplier'):
            tier_cost = standard * rate['fast_multiplier']
        db.execute(
            'INSERT OR IGNORE INTO request_estimates VALUES(?,?,?,?,?,?,?,?)',
            (
                key,
                VERSION,
                identifier(p.get('root_turn_id')),
                None if established else setting,
                'response' if raw else ('ledger_context' if established else ('thread_settings' if setting else None)),
                tier,
                standard,
                tier_cost,
            ),
        )
