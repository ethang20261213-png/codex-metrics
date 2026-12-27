import AppKit
import CoreGraphics

let folder = URL(fileURLWithPath: CommandLine.arguments[1], isDirectory: true)
try FileManager.default.createDirectory(at: folder, withIntermediateDirectories: true)
func drawIcon(_ side: Int) -> Data {
    let space = CGColorSpace(name: CGColorSpace.sRGB)!
    let c = CGContext(data: nil, width: side, height: side, bitsPerComponent: 8, bytesPerRow: side * 4,
                      space: space, bitmapInfo: CGImageAlphaInfo.premultipliedLast.rawValue)!
    c.scaleBy(x: CGFloat(side) / 1024, y: CGFloat(side) / 1024)
    func color(_ r: CGFloat, _ g: CGFloat, _ b: CGFloat, _ a: CGFloat = 1) -> CGColor {
        CGColor(srgbRed: r, green: g, blue: b, alpha: a)
    }
    let rect = CGRect(x: 82, y: 87, width: 860, height: 860)
    let shape = CGPath(roundedRect: rect, cornerWidth: 205, cornerHeight: 205, transform: nil)
    c.saveGState()
    if side >= 128 { c.setShadow(offset: CGSize(width: 0, height: -12), blur: 24, color: color(0, 0.06, 0.06, 0.36)) }
    c.setFillColor(color(0.04, 0.12, 0.16)); c.addPath(shape); c.fillPath()
    c.restoreGState()
    c.saveGState()
    c.addPath(shape); c.clip()
    let ground = CGGradient(colorsSpace: space, colors: [color(0.03, 0.13, 0.19), color(0.05, 0.25, 0.28), color(0.11, 0.37, 0.36)] as CFArray, locations: [0, 0.65, 1])!
    c.drawLinearGradient(ground, start: CGPoint(x: 760, y: 120), end: CGPoint(x: 120, y: 1010), options: [.drawsBeforeStartLocation, .drawsAfterEndLocation])
    if side >= 128 {
        c.setStrokeColor(color(0.60, 0.92, 0.83, 0.09))
        c.setLineWidth(3)
        for n in stride(from: 240, through: 790, by: 92) {
            c.move(to: CGPoint(x: 166, y: n)); c.addLine(to: CGPoint(x: 858, y: n))
            c.move(to: CGPoint(x: n, y: 170)); c.addLine(to: CGPoint(x: n, y: 855))
        }
        c.strokePath()
    }
    let points: [CGPoint] = [.init(x: 178,y: 421),.init(x: 335,y: 421),.init(x: 442,y: 660),
                             .init(x: 551,y: 345),.init(x: 628,y: 497),.init(x: 793,y: 650)]
    let path = CGMutablePath()
    path.move(to: points[0])
    for p in points.dropFirst() { path.addLine(to: p) }
    c.setLineCap(.round); c.setLineJoin(.round)
    c.saveGState()
    c.addPath(path); c.setLineWidth(side < 64 ? 75 : 62); c.replacePathWithStrokedPath(); c.clip()
    let line = CGGradient(colorsSpace: space, colors: [color(0.18,0.76,0.67), color(0.55,1,0.78), color(0.93,1,0.75)] as CFArray, locations: [0,0.63,1])!
    c.drawLinearGradient(line, start: CGPoint(x: 150,y: 0), end: CGPoint(x: 830,y: 0), options: [.drawsBeforeStartLocation, .drawsAfterEndLocation])
    c.restoreGState()
    c.setFillColor(color(0.92, 1, 0.77))
    c.fillEllipse(in: CGRect(x: 752,y: 609,width: 82,height: 82))
    c.restoreGState()
    c.addPath(shape); c.setStrokeColor(color(0.73,0.99,0.86,0.30)); c.setLineWidth(5); c.strokePath()
    return NSBitmapImageRep(cgImage: c.makeImage()!).representation(using: .png, properties: [:])!
}
for logical in [16,32,128,256,512] {
    for scale in [1,2] {
        let suffix = scale == 2 ? "@2x" : ""
        let url = folder.appendingPathComponent("icon_\(logical)x\(logical)\(suffix).png")
        try drawIcon(logical * scale).write(to: url)
    }
}
