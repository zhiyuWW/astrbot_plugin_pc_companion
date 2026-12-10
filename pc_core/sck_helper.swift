// Production ScreenCaptureKit single-frame helper (macOS 14+).
import Foundation
import ScreenCaptureKit
import ImageIO
import CoreGraphics

@main struct SCKCaptureHelper {
    static func main() async {
        guard #available(macOS 14.0, *) else { exit(2) }
        do {
            let content = try await SCShareableContent.excludingDesktopWindows(false, onScreenWindowsOnly: true)
            guard let display = content.displays.first(where: { $0.displayID == CGMainDisplayID() }) else {
                exit(3)
            }
            let filter = SCContentFilter(display: display, excludingWindows: [])
            while let line = readLine() {
                let parts = line.split(separator: " ", maxSplits: 4, omittingEmptySubsequences: false)
                guard parts.count == 5,
                      let x = Int(parts[0]), let y = Int(parts[1]),
                      let w = Int(parts[2]), let h = Int(parts[3]) else {
                    print("err bad_args"); fflush(stdout)
                    continue
                }
                let path = String(parts[4])
                let config = SCStreamConfiguration()
                config.showsCursor = false
                if w > 0 && h > 0 {
                    guard x >= 0, y >= 0, x + w <= display.width, y + h <= display.height else {
                        print("err out_of_bounds"); fflush(stdout)
                        continue
                    }
                    config.sourceRect = CGRect(x: x, y: y, width: w, height: h)
                    config.width = w
                    config.height = h
                } else {
                    config.width = display.width
                    config.height = display.height
                }
                do {
                    let frame = try await SCScreenshotManager.captureImage(contentFilter: filter, configuration: config)
                    let url = URL(fileURLWithPath: path) as CFURL
                    guard let dest = CGImageDestinationCreateWithURL(url, "public.png" as CFString, 1, nil) else {
                        print("err dest_create"); fflush(stdout)
                        continue
                    }
                    CGImageDestinationAddImage(dest, frame, nil)
                    guard CGImageDestinationFinalize(dest) else {
                        print("err dest_finalize"); fflush(stdout)
                        continue
                    }
                    print("ok \(frame.width) \(frame.height)"); fflush(stdout)
                } catch {
                    print("err capture_failed"); fflush(stdout)
                }
            }
        } catch {
            exit(4)
        }
    }
}
