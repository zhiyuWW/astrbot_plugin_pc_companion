// Benchmark-only, macOS 14+: xcrun swiftc -parse-as-library bench_sck_roi.swift -o /tmp/bench_sck_roi
import Foundation
import ScreenCaptureKit
import ImageIO
import CoreImage
import CoreMedia

// Accept only a completed frame whose host-clock PTS is newer than the request.
final class StreamFrames: NSObject, SCStreamOutput {
    let queue = DispatchQueue(label: "bench.sck.frames")
    let ready = DispatchSemaphore(value: 0)
    let context = CIContext()
    private var after: CMTime?
    private var pixel: CVPixelBuffer?
    func stream(_ stream: SCStream, didOutputSampleBuffer sample: CMSampleBuffer, of type: SCStreamOutputType) {
        guard let after, sample.presentationTimeStamp >= after,
              let info = (CMSampleBufferGetSampleAttachmentsArray(sample, createIfNecessary: false)
                as? [[SCStreamFrameInfo: Any]])?.first,
              let status = info[.status] as? Int, status == SCFrameStatus.complete.rawValue,
              let buffer = sample.imageBuffer else { return }
        pixel = buffer; self.after = nil; ready.signal()
    }
    func next(settle: CMTime) -> CGImage? {
        queue.sync { pixel = nil; after = CMClockGetTime(CMClockGetHostTimeClock()) + settle }
        guard ready.wait(timeout: .now()+1) == .success,
              let buffer = queue.sync(execute: { pixel }) else { return nil }
        let ci = CIImage(cvPixelBuffer: buffer)
        return context.createCGImage(ci, from: ci.extent)
    }
}

@main struct ROICapture {
    static func main() async throws {
        let args = CommandLine.arguments
        guard args.count == 6, let x = Int(args[1]), let y = Int(args[2]),
              let w = Int(args[3]), let h = Int(args[4]), w > 0, h > 0 else { exit(2) }
        let content = try await SCShareableContent.excludingDesktopWindows(false, onScreenWindowsOnly: true)
        guard let display = content.displays.first(where: { $0.displayID == CGMainDisplayID() }),
              x >= 0, y >= 0, x+w <= display.width, y+h <= display.height else { exit(3) }
        let filter = SCContentFilter(display: display, excludingWindows: [])
        let config = SCStreamConfiguration()
        config.sourceRect = CGRect(x: x, y: y, width: w, height: h)
        config.width = w; config.height = h; config.showsCursor = false
        let url = URL(fileURLWithPath: args[5]) as CFURL
        // Fixture trials start with a scene change. Sweep the timing guard without reading frame markers.
        let settle = CMTime(value: Int64(ProcessInfo.processInfo.environment["BENCH_SETTLE_MS"] ?? "0") ?? 0, timescale: 1000)
        let frames = StreamFrames()
        var stream: SCStream?
        if ProcessInfo.processInfo.environment["BENCH_SCK_STREAM"] == "1" {
            config.minimumFrameInterval = CMTime(value: 1, timescale: 60)
            config.queueDepth = 3
            let s = SCStream(filter: filter, configuration: config, delegate: nil)
            try s.addStreamOutput(frames, type: .screen, sampleHandlerQueue: frames.queue)
            try await s.startCapture()
            stream = s
        }
        while readLine() == "capture" {
            let frame: CGImage
            if stream != nil {
                guard let image = frames.next(settle: settle) else { exit(6) }
                frame = image
            } else {
                frame = try await SCScreenshotManager.captureImage(contentFilter: filter, configuration: config)
            }
            guard let dest = CGImageDestinationCreateWithURL(url, "public.png" as CFString, 1, nil) else { exit(4) }
            CGImageDestinationAddImage(dest, frame, nil)
            guard CGImageDestinationFinalize(dest) else { exit(5) }
            print("ok"); fflush(stdout)
        }
        if let stream { try await stream.stopCapture() }
    }
}
