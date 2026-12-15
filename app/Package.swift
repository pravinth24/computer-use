// swift-tools-version: 6.0
// Deep Dive macOS client. Builds with Command Line Tools only (no Xcode):
//   swift build && swift test
import Foundation
import PackageDescription

let v5: [SwiftSetting] = [.swiftLanguageMode(.v5)]

// With Command Line Tools only, swift-testing's Testing.framework lives outside
// the default search path. Add it when present (no-op under full Xcode).
let cltFrameworks = "/Library/Developer/CommandLineTools/Library/Developer/Frameworks"
let hasCLTTesting = FileManager.default.fileExists(atPath: cltFrameworks + "/Testing.framework")
// The CLT copy of _Testing_Foundation ships without a module, so the
// Testing+Foundation cross-import overlay is turned off.
let testSwift: [SwiftSetting] = v5 + (hasCLTTesting
    ? [.unsafeFlags(["-F", cltFrameworks, "-Xfrontend", "-disable-cross-import-overlays"])] : [])
let testLink: [LinkerSetting] = hasCLTTesting ? [.unsafeFlags(["-F", cltFrameworks, "-Xlinker", "-rpath", "-Xlinker", cltFrameworks])] : []

let package = Package(
    name: "Deep Dive",
    platforms: [.macOS(.v14)],
    products: [
        .library(name: "DeepDiveCore", targets: ["DeepDiveCore"]),
        .library(name: "DeepDiveClient", targets: ["DeepDiveClient"]),
        .executable(name: "DeepDiveApp", targets: ["DeepDiveApp"]),
        .executable(name: "deepdive-client", targets: ["deepdive-client"]),
        .executable(name: "FixtureApp", targets: ["FixtureApp"]),
    ],
    targets: [
        // Pure Foundation: protocol, parser, mapping, event planning, kill switch.
        .target(name: "DeepDiveCore", swiftSettings: v5),
        // macOS frameworks: capture, audio, executor, input tap, overlay, session.
        .target(
            name: "DeepDiveClient",
            dependencies: ["DeepDiveCore"],
            swiftSettings: v5,
            linkerSettings: [
                .linkedFramework("ScreenCaptureKit"),
                .linkedFramework("AVFoundation"),
                .linkedFramework("ApplicationServices"),
                .linkedFramework("AppKit"),
                .linkedFramework("Carbon"),
            ]
        ),
        .executableTarget(
            name: "DeepDiveApp",
            dependencies: ["DeepDiveCore", "DeepDiveClient"],
            swiftSettings: v5,
            linkerSettings: [.linkedFramework("Carbon"), .linkedFramework("Security")]
        ),
        .executableTarget(name: "deepdive-client", dependencies: ["DeepDiveCore", "DeepDiveClient"], swiftSettings: v5),
        .executableTarget(name: "FixtureApp", swiftSettings: v5),
        .testTarget(name: "DeepDiveAppTests", dependencies: ["DeepDiveApp"], swiftSettings: testSwift, linkerSettings: testLink),
        .testTarget(name: "DeepDiveCoreTests", dependencies: ["DeepDiveCore"], swiftSettings: testSwift, linkerSettings: testLink),
        .testTarget(
            name: "DeepDiveClientTests", dependencies: ["DeepDiveCore", "DeepDiveClient"],
            swiftSettings: testSwift, linkerSettings: testLink),
    ]
)
