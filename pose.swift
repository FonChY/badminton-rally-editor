import AVFoundation
import CoreImage
import Foundation
import Vision

// Emit normalized body landmarks from the already-rendered highlight video.
// No networking or model downloads are involved.
struct Landmark: Codable {
    let x: Double
    let y: Double
    let confidence: Float
}

struct PoseFrame: Codable {
    let time: Double
    let people: [[String: Landmark]]
}

let joints: [(String, VNHumanBodyPoseObservation.JointName)] = [
    ("nose", .nose), ("neck", .neck), ("root", .root),
    ("leftShoulder", .leftShoulder), ("rightShoulder", .rightShoulder),
    ("leftElbow", .leftElbow), ("rightElbow", .rightElbow),
    ("leftWrist", .leftWrist), ("rightWrist", .rightWrist),
    ("leftHip", .leftHip), ("rightHip", .rightHip),
    ("leftKnee", .leftKnee), ("rightKnee", .rightKnee),
    ("leftAnkle", .leftAnkle), ("rightAnkle", .rightAnkle)
]

func detect(_ image: CIImage, in bounds: CGRect, full: CGRect) throws -> [[String: Landmark]] {
    let crop = image.cropped(to: bounds).transformed(by: CGAffineTransform(translationX: -bounds.minX, y: -bounds.minY))
    let request = VNDetectHumanBodyPoseRequest()
    let handler = VNImageRequestHandler(ciImage: crop, orientation: .up, options: [:])
    try handler.perform([request])
    return try (request.results ?? []).map { observation -> [String: Landmark] in
        let points = try observation.recognizedPoints(.all)
        var landmarks: [String: Landmark] = [:]
        for (name, joint) in joints {
            if let point = points[joint], point.confidence >= 0.15 {
                let x = (bounds.minX + point.location.x * bounds.width) / full.width
                let y = 1 - (bounds.minY + point.location.y * bounds.height) / full.height
                landmarks[name] = Landmark(x: x, y: y, confidence: point.confidence)
            }
        }
        return landmarks
    }
}

func uniquePeople(_ observations: [[String: Landmark]]) -> [[String: Landmark]] {
    var people: [[String: Landmark]] = []
    for observation in observations.sorted(by: { $0.values.map(\.confidence).reduce(0, +) > $1.values.map(\.confidence).reduce(0, +) }) {
        guard let root = observation["root"] ?? observation["neck"] else { continue }
        let duplicate = people.contains { person in
            guard let other = person["root"] ?? person["neck"] else { return false }
            return abs(root.x - other.x) < 0.023 && abs(root.y - other.y) < 0.045
        }
        if !duplicate { people.append(observation) }
    }
    return people
}

func analyze() async throws {
    let arguments = CommandLine.arguments
    guard arguments.count >= 3, let fps = Double(arguments[2]), fps > 0 else {
        throw NSError(domain: "Pose", code: 1, userInfo: [NSLocalizedDescriptionKey: "Usage: pose VIDEO FPS [START END]"])
    }
    let asset = AVURLAsset(url: URL(fileURLWithPath: arguments[1]))
    guard let track = try await asset.loadTracks(withMediaType: .video).first else {
        throw NSError(domain: "Pose", code: 2, userInfo: [NSLocalizedDescriptionKey: "No video track"])
    }
    let reader = try AVAssetReader(asset: asset)
    let start = arguments.count > 3 ? Double(arguments[3]) ?? 0 : 0
    let duration = try await asset.load(.duration).seconds
    let transform = try await track.load(.preferredTransform)
    let orientation: CGImagePropertyOrientation
    if transform.b > 0.9 { orientation = .right }
    else if transform.b < -0.9 { orientation = .left }
    else if transform.a < -0.9 { orientation = .down }
    else { orientation = .up }
    let end = arguments.count > 4 ? Double(arguments[4]) ?? duration : duration
    reader.timeRange = CMTimeRange(start: CMTime(seconds: start, preferredTimescale: 600),
                                  end: CMTime(seconds: end, preferredTimescale: 600))
    let output = AVAssetReaderTrackOutput(track: track, outputSettings: [
        kCVPixelBufferPixelFormatTypeKey as String: kCVPixelFormatType_32BGRA
    ])
    output.alwaysCopiesSampleData = false
    reader.add(output)
    guard reader.startReading() else { throw reader.error ?? NSError(domain: "Pose", code: 3) }
    let encoder = JSONEncoder()
    var nextTime = start
    while let sample = output.copyNextSampleBuffer() {
        try autoreleasepool {
            let time = CMSampleBufferGetPresentationTimeStamp(sample).seconds
            guard time + 0.001 >= nextTime, let buffer = CMSampleBufferGetImageBuffer(sample) else { return }
            nextTime += 1 / fps
            if nextTime < time { nextTime = time + 1 / fps }
            let image = CIImage(cvPixelBuffer: buffer).oriented(orientation)
            let full = image.extent
            // Overlapping court-sized tiles recover smaller, distant players that
            // may be missed when the entire wide shot is downsampled by Vision.
            let tiles = [CGRect(x: 0, y: full.height * 0.16, width: full.width * 0.6, height: full.height * 0.68),
                         CGRect(x: full.width * 0.4, y: full.height * 0.16, width: full.width * 0.6, height: full.height * 0.68)]
            var detected = try detect(image, in: full, full: full)
            for tile in tiles { detected += try detect(image, in: tile.integral.intersection(full), full: full) }
            let people = uniquePeople(detected)
            let frame = PoseFrame(time: time, people: people)
            var data = try encoder.encode(frame)
            data.append(10)
            FileHandle.standardOutput.write(data)
        }
    }
    if reader.status == .failed { throw reader.error ?? NSError(domain: "Pose", code: 4) }
}

do {
    try await analyze()
} catch {
    FileHandle.standardError.write(Data((error.localizedDescription + "\n").utf8))
    exit(1)
}
