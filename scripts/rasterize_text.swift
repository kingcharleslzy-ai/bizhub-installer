// Development-only helper for scripts/build_qingyu_sample.py.
// Reads a JSON request from stdin: {"font": "<path to an OFL font file>",
// "items": [{"text": "...", "size": 18}]} and writes one JSON list of
// {"w": int, "h": int, "gray": "<base64 8-bit grayscale, ink=255>"}.
// It never touches the network and only reads the given font file.
import CoreGraphics
import CoreText
import Foundation

struct Item: Decodable { let text: String; let size: Double }
struct Request: Decodable { let font: String; let items: [Item] }
struct Bitmap: Encodable { let w: Int; let h: Int; let gray: String }

let input = FileHandle.standardInput.readDataToEndOfFile()
let request = try JSONDecoder().decode(Request.self, from: input)
guard let provider = CGDataProvider(filename: request.font), let cgFont = CGFont(provider) else {
    FileHandle.standardError.write("font unreadable\n".data(using: .utf8)!)
    exit(2)
}
var output: [Bitmap] = []
for item in request.items {
    let font = CTFontCreateWithGraphicsFont(cgFont, CGFloat(item.size), nil, nil)
    let attributes: [NSAttributedString.Key: Any] = [
        NSAttributedString.Key(kCTFontAttributeName as String): font,
        NSAttributedString.Key(kCTForegroundColorAttributeName as String): CGColor(gray: 1, alpha: 1),
    ]
    let line = CTLineCreateWithAttributedString(NSAttributedString(string: item.text, attributes: attributes))
    var ascent: CGFloat = 0, descent: CGFloat = 0, leading: CGFloat = 0
    let width = CTLineGetTypographicBounds(line, &ascent, &descent, &leading)
    let w = max(1, Int(ceil(width)) + 2)
    let h = max(1, Int(ceil(ascent + descent)) + 2)
    var pixels = [UInt8](repeating: 0, count: w * h)
    pixels.withUnsafeMutableBytes { buffer in
        let context = CGContext(data: buffer.baseAddress, width: w, height: h, bitsPerComponent: 8,
                                bytesPerRow: w, space: CGColorSpaceCreateDeviceGray(),
                                bitmapInfo: CGImageAlphaInfo.none.rawValue)!
        context.setShouldSmoothFonts(false)
        context.textPosition = CGPoint(x: 1, y: Double(descent) + 1)
        CTLineDraw(line, context)
    }
    output.append(Bitmap(w: w, h: h, gray: Data(pixels).base64EncodedString()))
}
FileHandle.standardOutput.write(try JSONEncoder().encode(output))
