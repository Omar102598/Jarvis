import SwiftUI
import PhotosUI
import UniformTypeIdentifiers

struct ChatView: View {
    @EnvironmentObject var glassesManager: GlassesManager
    @EnvironmentObject var chatViewModel: ChatViewModel
    @State private var inputText = ""
    @State private var isRecording = false
    @State private var micPulse: CGFloat = 1.0
    @State private var mediaItem: PhotosPickerItem?
    @State private var showMediaPicker = false
    @State private var showSourceChoice = false
    @State private var showCamera = false
    /// Photo/clip waiting in the composer. Picking media used to send it at
    /// once with a canned "What am I looking at?", so there was no moment to
    /// say what you actually wanted analysed. Now it waits here, ChatGPT-style:
    /// attach, type the question, send.
    @State private var pending: PendingMedia?
    /// The clipboard holds an image (e.g. a copied screenshot). SwiftUI's
    /// TextField only pastes text, so long-press → Paste did nothing with a
    /// screenshot; a system PasteButton offers it instead. `hasImages` reads
    /// the pasteboard's types only, so it never shows the "Allow Paste" prompt.
    @State private var clipboardHasImage = false
    /// changeCount of a clipboard image already pasted or dismissed, so the
    /// offer doesn't keep coming back for the same image.
    @State private var clipboardHandledCount = -1

    enum PendingMedia {
        case image(Data, UIImage?)
        case video(Data)

        var sizeMB: Double {
            switch self {
            case .image(let d, _), .video(let d): return Double(d.count) / 1_048_576
            }
        }
    }
    @FocusState private var fieldFocused: Bool

    var body: some View {
        ZStack {
            Color.jBg.ignoresSafeArea()
            scanLine
            VStack(spacing: 0) {
                header
                messageList
                if chatViewModel.isPlayingAudio {
                    audioWaveBar
                        .transition(.move(edge: .bottom).combined(with: .opacity))
                }
                inputBar
            }
        }
        .animation(.easeInOut(duration: 0.3), value: chatViewModel.isPlayingAudio)
        .onAppear {
            chatViewModel.glassesManager = glassesManager
            chatViewModel.startToolPolling()
            chatViewModel.startToolStream()
        }
        .onDisappear { chatViewModel.stopToolStream() }
        .onReceive(NotificationCenter.default.publisher(for: .jarvisActivateWake)) { _ in
            Task { await chatViewModel.sendVoice() }
        }
    }

    // MARK: - Header

    private var header: some View {
        ZStack {
            HStack {
                statusDot
                Spacer()
            }
            Text("J·A·R·V·I·S")
                .font(.system(size: 17, weight: .bold, design: .monospaced))
                .tracking(8)
                .foregroundColor(.jBlue)
                .shadow(color: .jBlue.opacity(0.8), radius: 8)
                .shadow(color: .jBlue.opacity(0.4), radius: 16)
        }
        .padding(.horizontal, 20)
        .padding(.vertical, 14)
        .background(Color.jCard)
        .overlay(Rectangle().frame(height: 1).foregroundColor(.jBorder), alignment: .bottom)
        .hudCorner()
    }

    private var statusDot: some View {
        Circle()
            .fill(glassesManager.isConnected ? Color.jGreen : Color.jBlueDim)
            .frame(width: 7, height: 7)
            .shadow(color: glassesManager.isConnected ? .jGreen : .jBlueDim, radius: 4)
    }

    // MARK: - Scan line

    private var scanLine: some View {
        GeometryReader { _ in
            ScanLineView()
        }
        .allowsHitTesting(false)
    }

    // MARK: - Message list

    private var messageList: some View {
        ScrollViewReader { proxy in
            ScrollView {
                if chatViewModel.messages.isEmpty {
                    emptyStateView
                        .frame(maxWidth: .infinity)
                        .padding(.top, 60)
                } else {
                    LazyVStack(alignment: .leading, spacing: 10) {
                        ForEach(chatViewModel.messages) { message in
                            MessageBubble(message: message)
                                .id(message.id)
                        }
                    }
                    .padding(.horizontal, 16)
                    .padding(.vertical, 12)
                }
            }
            // Drag the transcript to put the keyboard away — the expected
            // gesture in every chat app, and there was no way to dismiss it.
            .scrollDismissesKeyboard(.interactively)
            .onChange(of: chatViewModel.messages.count) {
                if let last = chatViewModel.messages.last {
                    withAnimation { proxy.scrollTo(last.id, anchor: .bottom) }
                }
            }
            // Tool calls stream in during a turn, so follow that growth too —
            // otherwise the newest rows appear below the fold.
            .onChange(of: chatViewModel.messages.last?.toolCalls.count ?? 0) {
                if let last = chatViewModel.messages.last {
                    withAnimation { proxy.scrollTo(last.id, anchor: .bottom) }
                }
            }
            // A reply landing doesn't change the count — the loading bubble
            // just grows into cards + text — so the view used to stay put with
            // the answer below the fold. Show it from its TOP, the way ChatGPT
            // does, so the cards are read first.
            .onChange(of: chatViewModel.messages.last?.isLoading ?? false) { wasLoading, isLoading in
                if wasLoading, !isLoading, let last = chatViewModel.messages.last {
                    withAnimation { proxy.scrollTo(last.id, anchor: .top) }
                }
            }
        }
    }

    // MARK: - Empty state

    private var emptyStateView: some View {
        VStack(spacing: 24) {
            IdleOrbView()
                .frame(width: 120, height: 120)
            VStack(spacing: 6) {
                HStack(spacing: 6) {
                    Circle()
                        .fill(Color.jGreen)
                        .frame(width: 6, height: 6)
                        .shadow(color: .jGreen, radius: 4)
                    Text("ONLINE")
                        .font(.system(size: 10, weight: .bold, design: .monospaced))
                        .tracking(4)
                        .foregroundColor(.jGreen)
                }
                Text("Say \"Hey Jarvis\" or type below")
                    .font(.system(size: 13, design: .monospaced))
                    .foregroundColor(.jBlueDim)
                    .multilineTextAlignment(.center)
            }
        }
        .padding(.horizontal, 40)
    }

    // MARK: - Audio wave bar

    private var audioWaveBar: some View {
        HStack(spacing: 12) {
            Image(systemName: "waveform")
                .font(.system(size: 12))
                .foregroundColor(.jBlueDim)
            Text("RESPONDING")
                .font(.system(size: 10, weight: .semibold, design: .monospaced))
                .tracking(2)
                .foregroundColor(.jBlueDim)
            Spacer()
            AudioWaveView(isAnimating: chatViewModel.isPlayingAudio)
        }
        .padding(.horizontal, 16)
        .padding(.vertical, 8)
        .background(Color.jCard)
        .overlay(Rectangle().frame(height: 1).foregroundColor(.jBorder), alignment: .top)
    }

    // MARK: - Media prompt

    /// Takes whatever the user typed so it can be asked about the photo/clip
    /// they're attaching, and clears the field the way sending a text turn does.
    ///
    /// Attaching media used to ignore the composer entirely, so a typed question
    /// would sit there unsent while the media was analysed against a generic
    /// prompt. nil means they typed nothing and the view model's default applies.
    private func consumeTypedPrompt() -> String? {
        let typed = inputText.trimmingCharacters(in: .whitespacesAndNewlines)
        guard !typed.isEmpty else { return nil }
        inputText = ""
        return typed
    }

    // MARK: - Input bar

    private var inputBar: some View {
        VStack(spacing: 0) {
            Rectangle().fill(Color.jBorder).frame(height: 1)
            if let pending {
                attachmentChip(pending)
            } else if clipboardHasImage {
                clipboardImageChip
            }
            HStack(spacing: 12) {
                // Glasses when they're connected; otherwise the phone's own
                // library. Previously this was hard-disabled without glasses,
                // which made image/video analysis unreachable on the phone.
                Button {
                    if glassesManager.isConnected {
                        let prompt = consumeTypedPrompt()
                        Task {
                            if let photoData = try? await glassesManager.capturePhoto() {
                                await chatViewModel.sendImage(photoData, prompt: prompt)
                            }
                        }
                    } else {
                        // Without glasses, ask rather than assume: shooting a
                        // clip now and picking an old one are different intents.
                        showSourceChoice = true
                    }
                } label: {
                    Image(systemName: glassesManager.isConnected ? "camera" : "photo.on.rectangle")
                        .font(.system(size: 16, weight: .medium))
                        .foregroundColor(.jBlueDim)
                }
                .disabled(chatViewModel.isProcessing)
                .photosPicker(isPresented: $showMediaPicker, selection: $mediaItem,
                              matching: .any(of: [.videos, .images]))
                .confirmationDialog("Add media", isPresented: $showSourceChoice,
                                    titleVisibility: .visible) {
                    if CameraPicker.isAvailable {
                        Button("Take Photo or Video") { showCamera = true }
                    }
                    Button("Choose from Library") { showMediaPicker = true }
                    Button("Cancel", role: .cancel) {}
                }
                .fullScreenCover(isPresented: $showCamera) {
                    CameraPicker { capture in
                        switch capture {
                        case .image(let data): attach(.image(data, UIImage(data: data)))
                        case .video(let data): attach(.video(data))
                        }
                    }
                    .ignoresSafeArea()
                }
                .onChange(of: mediaItem) { _, item in
                    guard let item else { return }
                    Task {
                        defer { mediaItem = nil }
                        guard let data = try? await item.loadTransferable(type: Data.self) else { return }
                        // A video's frames get sampled server-side (or handed to
                        // Gemini); an image goes down the existing image path.
                        if item.supportedContentTypes.contains(where: { $0.conforms(to: .movie) }) {
                            attach(.video(data))
                        } else {
                            attach(.image(data, UIImage(data: data)))
                        }
                    }
                }

                ZStack(alignment: .leading) {
                    if inputText.isEmpty {
                        Text("Message Jarvis...")
                            .font(.system(size: 14, design: .monospaced))
                            .foregroundColor(.jBlueDim.opacity(0.5))
                            .padding(.horizontal, 12)
                    }
                    TextField("", text: $inputText, axis: .vertical)
                        .font(.system(size: 14, design: .monospaced))
                        .foregroundColor(.jText)
                        .tint(.jBlue)
                        .lineLimit(1...4)
                        .focused($fieldFocused)
                        .padding(.horizontal, 12)
                        .padding(.vertical, 8)
                        .onSubmit { submitText() }
                }
                .background(Color.jCard)
                .overlay(
                    RoundedRectangle(cornerRadius: 8)
                        .stroke(fieldFocused ? Color.jBlue.opacity(0.6) : Color.jBorder, lineWidth: 1)
                )
                .cornerRadius(8)

                if inputText.isEmpty && pending == nil {
                    micButton
                } else {
                    sendButton
                }
            }
            .padding(.horizontal, 16)
            .padding(.vertical, 12)
            .background(Color.jCard)
        }
        .onAppear(perform: refreshClipboard)
        .onReceive(NotificationCenter.default.publisher(for: UIPasteboard.changedNotification)) { _ in
            refreshClipboard()
        }
        // A screenshot is usually copied in another app, then Jarvis is opened.
        .onReceive(NotificationCenter.default.publisher(for: UIApplication.didBecomeActiveNotification)) { _ in
            refreshClipboard()
        }
    }

    // MARK: - Clipboard image

    private func refreshClipboard() {
        let pb = UIPasteboard.general
        clipboardHasImage = pb.hasImages && pb.changeCount != clipboardHandledCount
    }

    private func dismissClipboardImage() {
        clipboardHandledCount = UIPasteboard.general.changeCount
        clipboardHasImage = false
    }

    private var clipboardImageChip: some View {
        HStack(spacing: 10) {
            Image(systemName: "doc.on.clipboard")
                .font(.system(size: 14))
                .foregroundColor(.jBlueDim)
            Text("Image on your clipboard")
                .font(.system(size: 12))
                .foregroundColor(.jText.opacity(0.7))
            Spacer()
            PasteButton(supportedContentTypes: [.image]) { providers in
                guard let provider = providers.first else { return }
                Task { @MainActor in
                    guard let data = await Self.loadImageData(provider) else { return }
                    dismissClipboardImage()
                    attach(.image(data, UIImage(data: data)))
                }
            }
            .labelStyle(.titleAndIcon)
            .buttonBorderShape(.capsule)
            .tint(.jBlue)
            .controlSize(.small)
            Button(action: dismissClipboardImage) {
                Image(systemName: "xmark.circle.fill")
                    .font(.system(size: 18))
                    .foregroundColor(.jText.opacity(0.4))
            }
        }
        .padding(.horizontal, 16)
        .padding(.top, 10)
        .background(Color.jCard)
    }

    /// Image bytes from a pasted item: the raw data when it has a
    /// representation (a screenshot is PNG), else the decoded UIImage as PNG.
    private static func loadImageData(_ provider: NSItemProvider) async -> Data? {
        if let data: Data = await withCheckedContinuation({ cont in
            provider.loadDataRepresentation(forTypeIdentifier: UTType.image.identifier) { data, _ in
                cont.resume(returning: data)
            }
        }), UIImage(data: data) != nil {
            return data
        }
        guard provider.canLoadObject(ofClass: UIImage.self) else { return nil }
        return await withCheckedContinuation { cont in
            provider.loadObject(ofClass: UIImage.self) { obj, _ in
                cont.resume(returning: (obj as? UIImage)?.pngData())
            }
        }
    }

    private var micButton: some View {
        Button {
            Task {
                isRecording = true
                withAnimation(.easeInOut(duration: 0.5).repeatForever(autoreverses: true)) {
                    micPulse = 1.12
                }
                await chatViewModel.sendVoice()
                isRecording = false
                micPulse = 1.0
            }
        } label: {
            ZStack {
                Circle()
                    .fill(isRecording ? Color.jGold : Color.jGreen)
                    .frame(width: 44, height: 44)
                    .shadow(color: isRecording ? .jGold.opacity(0.6) : .jGreen.opacity(0.6), radius: 8)
                    .scaleEffect(isRecording ? micPulse : 1.0)
                Image(systemName: isRecording ? "waveform" : "mic.fill")
                    .font(.system(size: 16, weight: .semibold))
                    .foregroundColor(.black)
            }
        }
        .disabled(chatViewModel.isProcessing && !isRecording)
    }

    private var sendButton: some View {
        Button(action: submitText) {
            ZStack {
                Circle()
                    .fill(Color.jBlue)
                    .frame(width: 44, height: 44)
                    .shadow(color: .jBlue.opacity(0.5), radius: 6)
                Image(systemName: "arrow.up")
                    .font(.system(size: 16, weight: .bold))
                    .foregroundColor(.black)
            }
        }
        .disabled(chatViewModel.isProcessing)
    }

    private func submitText() {
        let text = inputText.trimmingCharacters(in: .whitespacesAndNewlines)
        if let media = pending {
            // Typed text is the question about the media; empty falls back to
            // the view model's default prompt.
            pending = nil
            inputText = ""
            fieldFocused = false
            let prompt: String? = text.isEmpty ? nil : text
            Task {
                switch media {
                case .image(let data, _): await chatViewModel.sendImage(data, prompt: prompt)
                case .video(let data): await chatViewModel.sendVideo(data, prompt: prompt)
                }
            }
            return
        }
        guard !text.isEmpty else { return }
        inputText = ""
        fieldFocused = false
        Task { await chatViewModel.sendText(text) }
    }

    private func attach(_ media: PendingMedia) {
        pending = media
        fieldFocused = true   // straight to "what do you want to know about it?"
    }

    private func attachmentChip(_ media: PendingMedia) -> some View {
        HStack(spacing: 10) {
            Group {
                if case .image(_, let thumb?) = media {
                    Image(uiImage: thumb).resizable().scaledToFill()
                } else {
                    ZStack {
                        Color.jBg
                        Image(systemName: "video.fill").foregroundColor(.jBlue)
                    }
                }
            }
            .frame(width: 48, height: 48)
            .clipShape(RoundedRectangle(cornerRadius: 6))
            .overlay(RoundedRectangle(cornerRadius: 6).stroke(Color.jBorder, lineWidth: 1))

            VStack(alignment: .leading, spacing: 2) {
                Text({ if case .video = media { return "Video" } else { return "Photo" } }())
                    .font(.system(size: 13, weight: .semibold))
                    .foregroundColor(.jText)
                Text("Type what you want to know, or just send")
                    .font(.system(size: 11))
                    .foregroundColor(.jText.opacity(0.55))
            }
            Spacer()
            Button { pending = nil } label: {
                Image(systemName: "xmark.circle.fill")
                    .font(.system(size: 20))
                    .foregroundColor(.jText.opacity(0.5))
            }
        }
        .padding(.horizontal, 16)
        .padding(.top, 10)
        .background(Color.jCard)
    }
}

// MARK: - Scan line (extracted for cleanliness)

private struct ScanLineView: View {
    @State private var offset: CGFloat = -UIScreen.main.bounds.height

    var body: some View {
        Rectangle()
            .fill(Color.jBlue.opacity(0.35))
            .frame(height: 1)
            .offset(y: offset)
            .onAppear {
                let h = UIScreen.main.bounds.height
                offset = -h
                withAnimation(.linear(duration: 7).repeatForever(autoreverses: false)) {
                    offset = h
                }
            }
    }
}

// MARK: - Idle orb (empty state animation)

private struct IdleOrbView: View {
    @State private var pulse = false

    var body: some View {
        ZStack {
            ForEach(0..<3) { i in
                Circle()
                    .stroke(Color.jBlue.opacity(0.15 - Double(i) * 0.03), lineWidth: 1)
                    .frame(width: CGFloat(60 + i * 22), height: CGFloat(60 + i * 22))
                    .scaleEffect(pulse ? 1.08 : 0.94)
                    .animation(
                        .easeInOut(duration: 2.0).repeatForever(autoreverses: true)
                            .delay(Double(i) * 0.35),
                        value: pulse
                    )
            }
            Circle()
                .fill(
                    RadialGradient(
                        colors: [Color.jBlue.opacity(0.15), Color.jBg],
                        center: .center, startRadius: 0, endRadius: 30
                    )
                )
                .frame(width: 54, height: 54)
                .overlay(
                    Circle().stroke(Color.jBlue.opacity(0.4), lineWidth: 1)
                )
            Text("J")
                .font(.system(size: 26, weight: .bold, design: .monospaced))
                .foregroundColor(.jBlue)
                .shadow(color: .jBlue.opacity(0.8), radius: 6)
        }
        .onAppear { pulse = true }
    }
}

// MARK: - Audio wave view

struct AudioWaveView: View {
    let isAnimating: Bool
    private let barCount = 6
    @State private var heights: [CGFloat] = Array(repeating: 3, count: 6)

    let timer = Timer.publish(every: 0.10, on: .main, in: .common).autoconnect()

    var body: some View {
        HStack(spacing: 2.5) {
            ForEach(0..<barCount, id: \.self) { i in
                RoundedRectangle(cornerRadius: 1.5)
                    .fill(Color.jBlue)
                    .shadow(color: .jBlue.opacity(0.4), radius: 2)
                    .frame(width: 2.5, height: heights[i])
                    .animation(.easeInOut(duration: 0.1), value: heights[i])
            }
        }
        .frame(height: 20)
        .onReceive(timer) { _ in
            if isAnimating {
                heights = (0..<barCount).map { _ in CGFloat.random(in: 3...20) }
            } else if heights.first != 3 {
                heights = Array(repeating: 3, count: barCount)
            }
        }
    }
}

// MARK: - Message bubble

struct MessageBubble: View {
    let message: ChatMessage

    /// Render inline markdown (**bold**, *italic*, `code`) instead of showing
    /// the literal asterisks Jarvis writes.
    ///
    /// `.inlineOnlyPreservingWhitespace` keeps newlines — the default parser
    /// collapses them, which runs multi-line answers together. Falls back to
    /// the raw string if parsing fails, so malformed markdown still shows.
    static func rendered(_ text: String) -> AttributedString {
        (try? AttributedString(
            markdown: text,
            options: .init(interpretedSyntax: .inlineOnlyPreservingWhitespace)
        )) ?? AttributedString(text)
    }

    var body: some View {
        HStack {
            if message.role == .user { Spacer(minLength: 60) }
            Group {
                if message.role == .user {
                    VStack(alignment: .trailing, spacing: 6) {
                        if let data = message.imageData {
                            UserMediaThumb(data: data, isVideo: message.mediaIsVideo)
                        }
                        if !message.text.isEmpty {
                            Text(message.text)
                                .font(.system(size: 14))
                                .foregroundColor(.black)
                                .padding(.horizontal, 14)
                                .padding(.vertical, 10)
                                .background(Color.jBlue)
                                .cornerRadius(12)
                        }
                    }
                } else {
                    jarvisBubble
                }
            }
            // Replies with cards or structure need the room; plain chat keeps
            // the conversational inset.
            if message.role == .jarvis { Spacer(minLength: message.cards.isEmpty ? 40 : 8) }
        }
    }

    /// Tool calls render ABOVE the answer, the way Claude and ChatGPT show
    /// their work — and they appear DURING the turn, so a long multi-tool
    /// request shows what it is doing instead of a bare spinner.
    private var jarvisBubble: some View {
        VStack(alignment: .leading, spacing: 8) {
            if !message.toolCalls.isEmpty {
                ToolCallList(calls: message.toolCalls)
            }

            if message.isLoading {
                HStack(spacing: 8) {
                    ProgressView().tint(.jBlue).scaleEffect(0.8)
                    if !message.toolCalls.isEmpty {
                        Text("working…")
                            .font(.system(size: 11))
                            .foregroundColor(.jText.opacity(0.55))
                    }
                }
            } else {
                // Cards first, the way ChatGPT leads with its tracker: the data
                // up top, Jarvis's commentary underneath.
                ForEach(message.cards) { card in
                    ChatCardView(card: card)
                }
                if !message.text.isEmpty {
                    MarkdownText(text: message.text)
                    let shown = Set(message.cards.flatMap { $0.products.map(\.url) })
                    let links = LinkPreviewCache.links(in: message.text, excluding: shown)
                    if !links.isEmpty {
                        LinkPreviewList(urls: links)
                    }
                }
                if let media = message.mediaURL, let url = URL(string: media) {
                    MediaCard(url: url,
                              isVideo: media.contains(".m3u8"),
                              cachedData: message.imageData)
                }
            }
        }
        .padding(.horizontal, 14)
        .padding(.vertical, 10)
        .background(Color.jCard)
        .overlay(
            RoundedRectangle(cornerRadius: 12)
                .stroke(Color.jBlue.opacity(0.35), lineWidth: 1)
        )
        .cornerRadius(12)
    }
}

// MARK: - Inline tool calls (Claude/ChatGPT style)

/// A reply's tool calls as a connected timeline: a dot per call joined by a
/// spine, in the order they ran, with the answer following underneath.
///
/// Deliberately the same treatment as the dashboard's TOOL EVENTS panel, so the
/// two surfaces read identically rather than inventing separate vocabularies
/// for the same thing.
struct ToolCallList: View {
    let calls: [ToolEvent]

    var body: some View {
        VStack(alignment: .leading, spacing: 0) {
            ForEach(Array(calls.enumerated()), id: \.element.id) { idx, call in
                ToolCallRow(call: call, isLast: idx == calls.count - 1)
            }
        }
        .padding(.bottom, 2)
    }
}

private struct ToolCallRow: View {
    let call: ToolEvent
    let isLast: Bool
    @State private var expanded = false

    private var accent: Color { call.isFinished ? .jGreen : .jGold }

    private var hasDetail: Bool {
        !call.argsPreview.isEmpty || !call.resultPreview.isEmpty
    }

    private var timeString: String {
        guard let date = ISO8601DateFormatter().date(from: call.timestamp) else { return "" }
        let f = DateFormatter()
        f.dateFormat = "h:mm:ss a"
        return f.string(from: date)
    }

    var body: some View {
        HStack(alignment: .top, spacing: 9) {
            // The spine: a dot for this call, and a line continuing to the next
            // one. The line is dropped on the last row so the timeline ends
            // rather than trailing into the answer.
            VStack(spacing: 0) {
                Circle()
                    .fill(accent)
                    .frame(width: 7, height: 7)
                    .shadow(color: accent.opacity(0.6), radius: 3)
                    .padding(.top, 3)
                if !isLast {
                    Rectangle()
                        .fill(Color.jBorder)
                        .frame(width: 1)
                        .frame(maxHeight: .infinity)
                }
            }
            .frame(width: 12)

            VStack(alignment: .leading, spacing: 3) {
                Text(call.tool)
                    .font(.system(size: 12, weight: .semibold, design: .monospaced))
                    .foregroundColor(accent)
                    .lineLimit(1)

                if expanded {
                    if !call.argsPreview.isEmpty {
                        Text(call.argsPreview)
                            .font(.system(size: 10, design: .monospaced))
                            .foregroundColor(.jBlue.opacity(0.45))
                            .textSelection(.enabled)
                            .fixedSize(horizontal: false, vertical: true)
                    }
                    if !call.resultPreview.isEmpty {
                        Text(call.resultPreview)
                            .font(.system(size: 11))
                            .foregroundColor(.jText.opacity(0.6))
                            .textSelection(.enabled)
                            .fixedSize(horizontal: false, vertical: true)
                    }
                }

                if !timeString.isEmpty {
                    Text(timeString)
                        .font(.system(size: 9, design: .monospaced))
                        .foregroundColor(.jBlueDim.opacity(0.55))
                }
            }
            .frame(maxWidth: .infinity, alignment: .leading)
            .padding(.bottom, isLast ? 4 : 10)
            .contentShape(Rectangle())
            .onTapGesture {
                guard hasDetail else { return }
                withAnimation(.easeInOut(duration: 0.15)) { expanded.toggle() }
            }
        }
        .fixedSize(horizontal: false, vertical: true)
    }
}

// MARK: - Tap-to-view media card (Ring snapshots / live HLS streams)

import AVKit

/// The photo (or a video's first frame) the user sent, shown on their own
/// message the way ChatGPT shows an upload. Tap for full screen.
struct UserMediaThumb: View {
    let data: Data
    let isVideo: Bool
    @State private var showViewer = false

    var body: some View {
        if let ui = UIImage(data: data) {
            Image(uiImage: ui).resizable().scaledToFill()
                .frame(width: 200, height: 200 * min(max(ui.size.height / max(ui.size.width, 1), 0.6), 1.4))
                .clipped()
                .cornerRadius(12)
                .overlay {
                    if isVideo {
                        Image(systemName: "play.circle.fill")
                            .font(.system(size: 34))
                            .foregroundStyle(.white.opacity(0.9))
                            .shadow(radius: 4)
                    }
                }
                .onTapGesture { showViewer = true }
                .fullScreenCover(isPresented: $showViewer) {
                    MediaViewer(url: URL(string: "about:blank")!, isVideo: false,
                                cachedData: data)
                }
        }
    }
}

struct MediaCard: View {
    let url: URL
    let isVideo: Bool
    var cachedData: Data? = nil
    @State private var showViewer = false

    var body: some View {
        Group {
            if isVideo {
                HStack(spacing: 8) {
                    Image(systemName: "play.circle.fill").font(.system(size: 28))
                    Text("LIVE VIEW — tap to play")
                        .font(.system(size: 12, weight: .semibold, design: .monospaced))
                }
                .foregroundColor(.jBlue)
                .frame(maxWidth: .infinity, minHeight: 64)
                .background(Color.jBlue.opacity(0.08))
                .cornerRadius(10)
            } else if let data = cachedData, let ui = UIImage(data: data) {
                // Rendered from pinned bytes — cannot re-fetch or vanish.
                Image(uiImage: ui).resizable().scaledToFill()
                    .frame(maxWidth: 260, maxHeight: 160)
                    .clipped()
                    .cornerRadius(10)
            } else {
                AsyncImage(url: url) { phase in
                    switch phase {
                    case .success(let image):
                        image.resizable().scaledToFill()
                    case .failure:
                        Label("snapshot unavailable", systemImage: "video.slash")
                            .font(.system(size: 12, design: .monospaced))
                            .foregroundColor(.jBlueDim)
                    default:
                        ProgressView().tint(.jBlue)
                    }
                }
                .frame(maxWidth: 260, maxHeight: 160)
                .clipped()
                .cornerRadius(10)
            }
        }
        .onTapGesture { showViewer = true }
        .fullScreenCover(isPresented: $showViewer) {
            MediaViewer(url: url, isVideo: isVideo, cachedData: cachedData)
        }
    }
}

struct MediaViewer: View {
    let url: URL
    let isVideo: Bool
    var cachedData: Data? = nil
    @Environment(\.dismiss) private var dismiss
    @State private var player: AVPlayer? = nil

    var body: some View {
        ZStack(alignment: .topTrailing) {
            Color.black.ignoresSafeArea()
            if isVideo {
                VideoPlayer(player: player)
                    .ignoresSafeArea()
                    .onAppear {
                        let p = AVPlayer(url: url)
                        player = p
                        p.play()
                    }
                    .onDisappear { player?.pause() }
            } else if let data = cachedData, let ui = UIImage(data: data) {
                Image(uiImage: ui).resizable().scaledToFit()
            } else {
                AsyncImage(url: url) { phase in
                    if case .success(let image) = phase {
                        image.resizable().scaledToFit()
                    } else {
                        ProgressView().tint(.white)
                    }
                }
            }
            Button {
                dismiss()
            } label: {
                Image(systemName: "xmark.circle.fill")
                    .font(.system(size: 32))
                    .foregroundColor(.white.opacity(0.85))
                    .padding()
            }
        }
    }
}
