// Draws the app icon: a blue squircle with a white chip. Run by build.sh; writes an .iconset.
import AppKit

let out = URL(fileURLWithPath: CommandLine.arguments[1])
try? FileManager.default.createDirectory(at: out, withIntermediateDirectories: true)

func draw(_ size: Int) -> Data {
    let s = CGFloat(size)
    let rep = NSBitmapImageRep(bitmapDataPlanes: nil, pixelsWide: size, pixelsHigh: size, bitsPerSample: 8,
                               samplesPerPixel: 4, hasAlpha: true, isPlanar: false, colorSpaceName: .deviceRGB,
                               bytesPerRow: 0, bitsPerPixel: 0)!
    NSGraphicsContext.saveGraphicsState()
    NSGraphicsContext.current = NSGraphicsContext(bitmapImageRep: rep)
    let u = s / 1024  // Apple's icon grid: a 824 pt body inside 1024
    let body = NSRect(x: 100 * u, y: 100 * u, width: 824 * u, height: 824 * u)
    let shape = NSBezierPath(roundedRect: body, xRadius: 185 * u, yRadius: 185 * u)
    NSGraphicsContext.current?.saveGraphicsState()
    let shadow = NSShadow()
    shadow.shadowColor = NSColor.black.withAlphaComponent(0.28)
    shadow.shadowBlurRadius = 18 * u
    shadow.shadowOffset = NSSize(width: 0, height: -8 * u)
    shadow.set()
    NSColor.white.setFill()
    shape.fill()
    NSGraphicsContext.current?.restoreGraphicsState()
    NSGradient(colors: [NSColor(srgbRed: 0.27, green: 0.64, blue: 1, alpha: 1),
                        NSColor(srgbRed: 0.0, green: 0.32, blue: 0.86, alpha: 1)])!.draw(in: shape, angle: -90)

    // The chip: a rounded body with eight pins and a notch.
    let white = NSColor.white
    let chip = NSRect(x: 322 * u, y: 302 * u, width: 380 * u, height: 420 * u)
    white.withAlphaComponent(0.96).setFill()
    for i in 0..<4 {
        let y = chip.minY + (58 + CGFloat(i) * 100) * u
        NSBezierPath(roundedRect: NSRect(x: chip.minX - 92 * u, y: y, width: 120 * u, height: 40 * u), xRadius: 14 * u, yRadius: 14 * u).fill()
        NSBezierPath(roundedRect: NSRect(x: chip.maxX - 28 * u, y: y, width: 120 * u, height: 40 * u), xRadius: 14 * u, yRadius: 14 * u).fill()
    }
    NSBezierPath(roundedRect: chip, xRadius: 46 * u, yRadius: 46 * u).fill()
    NSColor(srgbRed: 0.05, green: 0.38, blue: 0.9, alpha: 1).setFill()
    NSBezierPath(ovalIn: NSRect(x: chip.minX + 52 * u, y: chip.maxY - 112 * u, width: 60 * u, height: 60 * u)).fill()
    NSGraphicsContext.restoreGraphicsState()
    return rep.representation(using: .png, properties: [:])!
}

for base in [16, 32, 128, 256, 512] {
    try! draw(base).write(to: out.appendingPathComponent("icon_\(base)x\(base).png"))
    try! draw(base * 2).write(to: out.appendingPathComponent("icon_\(base)x\(base)@2x.png"))
}
