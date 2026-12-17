import Foundation
import Vision

let data = FileHandle.standardInput.readDataToEndOfFile()
let request = VNRecognizeTextRequest()
if CommandLine.arguments.contains("--fast") {
    request.recognitionLevel = .fast
} else {
    request.recognitionLevel = .accurate
    request.recognitionLanguages = ["zh-Hans", "en-US"]
}
request.usesLanguageCorrection = false

do {
    try VNImageRequestHandler(data: data, options: [:]).perform([request])
    let lines = (request.results ?? []).compactMap { $0.topCandidates(1).first?.string }
    print(lines.joined(separator: "\n").prefix(2000))
} catch {
    exit(1)
}
