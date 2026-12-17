// Production ScreenCaptureKit single-frame helper (macOS 14+).
// Supports display/region capture (`x y w h path`) and window capture (`win <window_id> <path>`).
import Foundation
import ScreenCaptureKit
import ImageIO
import CoreGraphics

@main struct SCKCaptureHelper {
    static func writePNG(_ frame: CGImage, to path: String) -> String {
        let url = URL(fileURLWithPath: path) as CFURL
        guard let dest = CGImageDestinationCreateWithURL(url, "public.png" as CFString, 1, nil) else {
            return "err dest_create"
        }
        CGImageDestinationAddImage(dest, frame, nil)
        guard CGImageDestinationFinalize(dest) else {
            return "err dest_finalize"
        }
        return "ok \(frame.width) \(frame.height)"
    }

    static func main() async {
        guard #available(macOS 14.0, *) else { exit(2) }
        do {
            let content = try await SCShareableContent.excludingDesktopWindows(false, onScreenWindowsOnly: true)
            guard let display = content.displays.first(where: { $0.displayID == CGMainDisplayID() }) else {
                exit(3)
            }
            let displayFilter = SCContentFilter(display: display, excludingWindows: [])
            while let line = readLine() {
                if line.hasPrefix("win ") {
                    let parts = line.split(separator: " ", maxSplits: 2, omittingEmptySubsequences: false)
                    guard parts.count == 3, let wid = UInt32(parts[1]), wid > 0 else {
                        print("err bad_win_args"); fflush(stdout)
                        continue
                    }
                    let path = String(parts[2])
                    do {
                        let cur = try await SCShareableContent.excludingDesktopWindows(false, onScreenWindowsOnly: false)
                        guard let target = cur.windows.first(where: { $0.windowID == wid }) else {
                            print("err window_not_found"); fflush(stdout)
                            continue
                        }
                        let wFilter = SCContentFilter(desktopIndependentWindow: target)
                        let wCfg = SCStreamConfiguration()
                        wCfg.showsCursor = false
                        wCfg.ignoreShadowsSingleWindow = true
                        guard let fw = Int(exactly: target.frame.width.rounded()),
                              let fh = Int(exactly: target.frame.height.rounded()), fw > 0, fh > 0 else {
                            print("err bad_window_size"); fflush(stdout)
                            continue
                        }
                        wCfg.width = fw
                        wCfg.height = fh
                        let frame = try await SCScreenshotManager.captureImage(contentFilter: wFilter, configuration: wCfg)
                        guard frame.width == fw, frame.height == fh else {
                            print("err unexpected_size"); fflush(stdout)
                            continue
                        }
                        print(writePNG(frame, to: path)); fflush(stdout)
                    } catch {
                        print("err win_capture_failed"); fflush(stdout)
                    }
                    continue
                }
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
                } else if x == 0 && y == 0 && w == 0 && h == 0 {
                    config.width = display.width
                    config.height = display.height
                } else {
                    print("err bad_region"); fflush(stdout)
                    continue
                }
                do {
                    let frame = try await SCScreenshotManager.captureImage(contentFilter: displayFilter, configuration: config)
                    print(writePNG(frame, to: path)); fflush(stdout)
                } catch {
                    print("err capture_failed"); fflush(stdout)
                }
            }
        } catch {
            exit(4)
        }
    }
}
