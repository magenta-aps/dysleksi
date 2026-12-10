import { InstructionSequenceRunner } from "./instruction.js";
import { requestWakeLock } from "./utils.js";
import { releaseWakeLock } from "./utils.js";
import { unlockAudioOnGesture } from "./utils.js";
import { preventDoubleTapZoom } from "./utils.js";
import { PING_MS } from "./utils.js";
import { WebRTCPeer } from "../webRTC.js";
import { fallbackOnWebRTCFailure, WEBRTC_DEADLINE_MS } from "../webSocketChannel.js";
import { WINDOW_BLOCKED_EVENT } from "./window-lock.js";
import { listenForRedirect } from "../redirect.js";
import { getAssignmentSocket } from "../ws.js";

export class StudentTestView {
    assignmentId;
    domElements;
    student;
    // Group tests have no recorder
    mediaRecorder;

    currentPart = null;
    previousPart = null;
    currentPartIndex = null;
    currentQuestion = null;
    currentQuestionIndex = null;
    showingOutro = false;
    showingInstructions = false;
    isPracticing = false;
    repeatQuestionIndex = null;
    displayedAt = null;
    pausedSince = null;
    pausedDuration = 0;
    paused = false;
    connectionLost = false;
    windowBlocked = false;
    frozen = false;
    rejoinIntervalId = null;
    summaryVoiceOver = true;

    constructor(test, assignmentId, domElements, student) {
        preventDoubleTapZoom();
        this.test = test;
        this.peer = new WebRTCPeer();
        this.channel = this.peer.studentSetup(student, assignmentId);
        this.assignmentId = assignmentId;
        this.domElements = domElements;
        this.student = student;
        // Messages the teacher has not confirmed yet, oldest first
        this.outbox = new Map();
        this._listenOnChannel(this.channel);

        // Fallback to websocket communication in case webRTC fails
        // Websocket communication does NOT work offline.
        fallbackOnWebRTCFailure(this.channel, {
            chatSocket: getAssignmentSocket(assignmentId),
            assignmentId: assignmentId,
            studentId: student.id,
            onFallback: (channel) => {
                this.peer.close();
                this.channel = channel;
                this._listenOnChannel(channel);
            },
        });
        // The teacher's timers are throttled while their window is hidden, but their
        // answers are not. So the student asks whether the teacher is still there
        // instead of the other way around
        this.heartbeatIntervalId = setInterval(() => {
            this.channel.send({
                event: "student.heartbeat",
                assignmentId: assignmentId,
                student: student,
            });
        }, PING_MS);
        // Also notice a teacher who never answers, once WebRTC had time to fall back
        this.teacherTimeoutId = setTimeout(
            () => this.onConnectionLost(),
            WEBRTC_DEADLINE_MS + 3 * PING_MS,
        );
        document.addEventListener(WINDOW_BLOCKED_EVENT, () => {
            this.windowBlocked = true;
            clearInterval(this.heartbeatIntervalId);
            clearTimeout(this.teacherTimeoutId);
            clearInterval(this.rejoinIntervalId);
            if (this.connectionLost) {
                this.connectionLost = false;
                this.domElements.hideConnectionLostOverlay();
            }
            this.channel.close();
            this.clearTimeout();
            this.clearReminder();
            this.clearPartTimeout();
            this.audioContext.suspend();
        });
        window.addEventListener("offline", () => {
            this.onConnectionLost();
        });
        this.audioContext = unlockAudioOnGesture();
        // iOS interrupts the audio when the page is swiped away. The audio may
        // stay silent after resuming, so the student must reload the test.
        this.audioContext.addEventListener("statechange", () => {
            if (
                this.audioContext.state === "interrupted" &&
                !this.windowBlocked &&
                !this.student.cancelled
            ) {
                this.domElements.showAudioLostOverlay();
            }
        });
        this.domElements.setReloadButtonListener(() => window.location.reload());
        document.addEventListener("click", (e) => this.restartReminder(e), true);
        this.failedAttempts = 0;
        this.cancelAudio = false;
        listenForRedirect(student.id, assignmentId, ["session.start"]);
    }

    questionTitle(practice = false) {
        if (practice) {
            return `${this.currentQuestionIndex + 1}/${this.currentPart.practice.length} (${this.currentPart.name}) - Instruktion`;
        } else {
            return `${this.currentQuestionIndex + 1}/${this.currentPart.questions.length} (${this.currentPart.name})`;
        }
    }

    _listenOnChannel(channel) {
        channel.addEventListener("message", (e) => {
            this.onChatMessage(e.detail);
        });
        channel.addEventListener("open", () => {
            this._resendUnconfirmed();
        });
    }

    send(data) {
        data.assignmentId = this.assignmentId;
        data.uuid = crypto.randomUUID();
        data.student = this.student;
        console.log("Chat: sending", data);

        // Exclude audio.detected / audio.quiet / audio.silent
        if (!data.event.startsWith("audio.")) {
            this.outbox.set(data.uuid, { message: data, sentAt: Date.now() });
        }
        this.channel.send(data);
    }

    _resendUnconfirmed() {
        this.channel.messageQueue = [];
        for (const { message } of this.outbox.values()) {
            this.channel.send(message);
        }
    }

    _resendStale() {
        for (const { message, sentAt } of this.outbox.values()) {
            if (Date.now() - sentAt >= PING_MS) {
                this.channel.send(message);
            }
        }
    }

    onChatMessage(data) {
        if (data.event === "teacher.heartbeat") {
            this._markTeacherSeen();
            this._resendStale();
            return;
        }

        if (data.event === "message.received") {
            this.outbox.delete(data.uuid);
            return;
        }

        console.log("Chat: received", data);

        if (data.event === "test.cancelled" && !this.completed) {
            this.onTestComplete(true);
        }

        if (data.event === "test.paused") {
            this.pauseTest();
        }

        if (data.event === "test.resume") {
            this.resumeTest();
        }
    }

    _markTeacherSeen() {
        clearTimeout(this.teacherTimeoutId);
        clearInterval(this.rejoinIntervalId);
        this.rejoinIntervalId = null;
        this.connectionLost = false;
        this.domElements.hideConnectionLostOverlay();
        this._unfreeze();
        this.teacherTimeoutId = setTimeout(() => {
            this.onConnectionLost();
        }, 3 * PING_MS);
    }

    onConnectionLost() {
        if (this.windowBlocked || this.student.cancelled) {
            return;
        }
        this.connectionLost = true;
        this.domElements.showConnectionLostOverlay();
        this._freeze();
        if (this.rejoinIntervalId !== null) {
            return;
        }
        this.channel.reconnect();
        this.rejoinIntervalId = setInterval(() => {
            this.channel.reconnect();
        }, PING_MS);
    }

    _freeze() {
        if (this.frozen) {
            return;
        }
        this.frozen = true;

        // Remember which timers were running so that unfreezing restores exactly
        // those (and no reminder sound fires while frozen).
        this._frozenHadQuestionTimers =
            this.questionTimeoutId != null || this.questionReminderId != null;
        this._frozenHadPartTimeout = this.partTimeoutId != null;

        this.clearTimeout();
        this.clearReminder();
        this.clearPartTimeout();

        this.audioContext.suspend();
    }

    _unfreeze() {
        // A test that is still paused, or still without a teacher, stays frozen.
        if (!this.frozen || this.paused || this.connectionLost) {
            return;
        }
        this.frozen = false;

        this.audioContext.resume();

        // Re-initiate the question timeout and reminder sounds.
        if (this._frozenHadQuestionTimers && this.currentQuestion) {
            this.setupReminder();
        }

        // Re-initiate the part timeout.
        if (
            this._frozenHadPartTimeout &&
            this.currentPart &&
            typeof this.onPartTimeout === "function"
        ) {
            this.setupPartTimeout();
        }
    }

    // Called when a question is put on screen. The student's answer time is
    // measured from here, leaving out whatever time the test spends on pause.
    startAnswerTimer() {
        this.displayedAt = document.timeline.currentTime;
        this.pausedDuration = 0;
    }

    answerDuration(answeredAt) {
        return answeredAt - this.displayedAt - this.pausedDuration;
    }

    pauseTest() {
        if (!this.paused) {
            this.pausedSince = document.timeline.currentTime;
        }
        this.paused = true;
        this._freeze();

        // Cover the student's interface with the pause overlay. It sits on top
        // of everything and intercepts all clicks/taps, so all buttons are
        // effectively invalidated while paused.
        this.domElements.showPauseOverlay();

        this.send({
            event: "test.paused",
            message: "Testen er sat på pause",
        });
    }

    resumeTest() {
        this.paused = false;
        this.pausedDuration += document.timeline.currentTime - this.pausedSince;

        // Uncover the interface so the student can interact with it again.
        this.domElements.hidePauseOverlay();

        this._unfreeze();

        this.send({
            event: "test.resumed",
            message: "Testen er genoptaget",
        });
    }

    start() {
        requestWakeLock();
        this.setPart(this.test.getFirstUnansweredTestPartIndex(this.student));
        this.startIntro();

        this.send({
            event: "test.started",
        });
        this.domElements.setRepeatButtonListener(() => this.repeat());
        this.domElements.setReplayInstructionsButtonListener(() =>
            this.runInstructions(),
        );
    }

    startIntro() {
        this.domElements._setButtonListener(this.domElements.endIntroButton, () =>
            this.endIntro(),
        );
        this.domElements.showSkipToPartButtons(this.test.parts, (partIndex) =>
            this.skipToPart(partIndex),
        );
    }

    // Directly skip to a testpart. Only available in DEBUG mode
    skipToPart(partIndex) {
        this.domElements.hideIntro();
        this.setPart(partIndex);
        this.showFirstQuestion(this.canPractice());
    }

    startTestPartOutro() {
        this.showingOutro = true;
        this.domElements.showTestPartOutro();
        this.domElements.hideTestContainer();

        this.domElements._setButtonListener(
            this.domElements.endTestPartOutroButton,
            () => this.endTestPartOutro(),
        );

        this.showTestPartOutroUI();
    }

    showTestPartOutroUI() {
        if (this.previousPart) {
            this.domElements.setTestPartOutroText(
                this.previousPart.name +
                    ' <span class="checkmark"><i class="ph-fill ph-check-fat"></i></span>',
            );
            this.domElements.showTestPartOutroImage();

            this.domElements.playSound(
                this.previousPart.completionSource,
                this.audioContext,
            );
        } else {
            this.domElements.hideTestPartOutroImage();
        }
    }

    startBreak() {
        this.domElements.showTestBreak();
        this.domElements.hideTestPartOutro();

        // Inden du går videre til den næste deltest kan du holde pause.
        // Tryk på grøn knap når du er klar.
        this.domElements.playSound("/static/audio/1t.9.wav", this.audioContext);
        this.domElements._setButtonListener(this.domElements.endBreakButton, () => {
            this.domElements.interruptSound();
            this.endBreak();
        });
    }

    sleep(ms) {
        return new Promise((resolve, reject) => {
            setTimeout(() => {
                if (this.cancelAudio) reject(new Error("cancelled"));
                else resolve();
            }, ms);
        });
    }

    async startSoundCalibration() {
        this.domElements.setBodyBackground("#E5ECF2"); // Light blue
        this.cancelAudio = false;
        this.domElements.hideElement(this.domElements.endSoundCalibrationButton);
        this.domElements.showSoundCalibration();

        this.domElements._setButtonListener(
            this.domElements.endSoundCalibrationButton,
            () => this.endSoundCalibration(),
        );
        this.domElements._setButtonListener(
            this.domElements.skipSoundCalibrationButton,
            () => {
                this.cancelAudio = true;
                this.domElements.interruptSound();
                this.endSoundCalibration();
            },
        );

        this.domElements.speakerButton.classList.add("playing");

        // It should not be possible to click the button while audio is playing
        this.domElements.speakerButton.disabled = true;

        try {
            // Testen starter om lidt.
            await this.domElements.playSound(
                "/static/audio/1t.1.wav",
                this.audioContext,
            );
            await this.sleep(750);

            // Først skal du justere lyden ved hjælp af iPadens lydknap.
            await this.domElements.playSound(
                "/static/audio/1t.2.wav",
                this.audioContext,
            );
            await this.sleep(750);

            // Tryk grøn når du er klar.
            await this.domElements.playSound(
                "/static/audio/1t.4.wav",
                this.audioContext,
            );
            this.domElements.speakerButton.classList.remove("playing");

            this.domElements.showElement(this.domElements.endSoundCalibrationButton);

            // Clicking the speaker icon will play start the sound calibration routine
            // over again
            this.domElements.speakerButton.disabled = false;
            this.domElements._setButtonListener(this.domElements.speakerButton, () =>
                this.startSoundCalibration(),
            );
        } catch (e) {
            if (e.message !== "cancelled") throw e;
            // cancelled — just exit silently
        }
    }

    async startSummary() {
        console.log("Test started, showing summary");
        this.cancelAudio = false;
        this.domElements.hideElement(this.domElements.endSummaryButton);
        this.domElements.showSummary(this.test.parts, this.student);

        this.domElements._setButtonListener(this.domElements.endSummaryButton, () =>
            this.endSummary(),
        );

        this.domElements._setButtonListener(this.domElements.skipSummaryButton, () => {
            this.cancelAudio = true;
            this.domElements.interruptSound();
            this.endSummary();
        });

        try {
            if (this.summaryVoiceOver) {
                // Du kommer til at arbejde med forskellige opgaver.
                await this.domElements.playSound(
                    "/static/audio/1t.5.wav",
                    this.audioContext,
                );
                await this.sleep(750);

                // Du får at vide, hvergang en ny deltests skal starte.
                await this.domElements.playSound(
                    "/static/audio/1t.6.wav",
                    this.audioContext,
                );
                await this.sleep(750);

                // Tryk grøn når du er klar.
                await this.domElements.playSound(
                    "/static/audio/1t.7.wav",
                    this.audioContext,
                );
            }

            this.domElements.showElement(this.domElements.endSummaryButton);
        } catch (e) {
            if (e.message !== "cancelled") throw e;
            // cancelled — just exit silently
        }
    }

    endSummary() {
        this.domElements.hideSummary();
        this.showFirstQuestion(this.canPractice());
    }

    endBreak() {
        this.domElements.hideTestBreak();
        this.showFirstQuestion(this.canPractice());
    }

    endIntro() {
        this.domElements.hideIntro();

        if (this.test.completedByStudent(this.student)) {
            this.setPart(this.test.parts.length - 1);
            this.onTestComplete();
        } else {
            if (this.student.hasResults) {
                // If the student has already answered some questions, do not
                // force him to go through the sound calibration again.
                // see https://redmine.magenta.dk/issues/70626
                this.showFirstQuestion(this.canPractice());
            } else {
                this.startSoundCalibration();
            }
        }
    }

    endTestPartOutro() {
        this.domElements.hideTestPartOutro();
        this.showingOutro = false;
        this.startBreak();
    }

    endSoundCalibration() {
        this.domElements.resetBodyBackground();
        this.domElements.hideSoundCalibration();
        if (this.test.parts.length > 1) {
            this.startSummary();
        } else {
            this.showFirstQuestion(this.canPractice());
        }
    }

    canPractice() {
        return this.currentPart.practice.length > 0;
    }

    isOutro() {
        return Boolean(
            this.currentQuestion.instruction_sequence?.instructions.some(
                (instruction) => instruction.action === "setRepeatButtonDestination",
            ),
        );
    }

    updateNextButtonClass() {
        if (
            this.isOutro() ||
            (this.isPracticing &&
                this.currentPart.practice.length > 0 &&
                this.currentQuestionIndex === this.currentPart.practice.length - 1)
        ) {
            // Outro eller sidste spørgsmål i øveopgave
            this.domElements.setNextButtonClass("start-part-btn"); // Blå knap
        } else {
            this.domElements.setNextButtonClass("next-btn"); // Grøn knap med pil
        }
    }

    async showFirstQuestion(isPracticing = false) {
        this.isPracticing = isPracticing;
        console.log(
            "Showing first question",
            this.isPracticing ? "(practice)" : "(test)",
        );
        this.domElements.hideTestPartOutro();
        // E.g. "Hvad er nonord?", which only has practice questions
        if (!this.isPracticing && this.currentPart.questions.length === 0) {
            this.onPartComplete();
            return false;
        }
        const firstUnanswered = this.isPracticing
            ? 0
            : this.currentPart.getFirstUnansweredQuestionIndex(this.student);
        this.domElements.showTestContainer();
        const canShow = await this.showQuestion(this.isPracticing, firstUnanswered);
        if (!this.isPracticing && Number(this.currentPart.timeout) > 1) {
            this.setupPartTimeout();
        }
        return canShow;
    }

    async onTestComplete(cancelled = false) {
        if (this.mediaRecorder) {
            await this.mediaRecorder.stop();
        }
        console.log("Test complete");
        releaseWakeLock();
        // A student who is done with the test does not need the teacher anymore
        clearTimeout(this.teacherTimeoutId);
        this.clearReminder();
        clearInterval(this.rejoinIntervalId);
        this.domElements.hideInstructions();
        this.domElements.showQuestionChallenge();

        if (cancelled) {
            this.student.cancelled = true;
            this.send({
                event: "test.cancelled",
                message: "Testen er afbrudt",
            });
            this.clearTimeout();
            this.clearPartTimeout();
            this.audioContext.suspend();
            this.domElements.showTestCancelled();
            return;
        }

        this.completed = true;
        this.send({
            event: "test.complete",
            message: "Testen er afsluttet",
        });

        this.domElements.hideAll();

        if (this.test.parts.length > 1) {
            this.domElements.showSummary(this.test.parts, this.student, true);

            if (this.summaryVoiceOver) {
                // Du er færdig med alle deltest. Tak.
                this.domElements.playSound(
                    "/static/audio/1t.10.wav",
                    this.audioContext,
                );
            }
        } else {
            this.domElements.showTestExit();
            this.domElements.playSound(
                this.currentPart.completionSource,
                this.audioContext,
            );
        }
    }

    // ---- Parts ----

    setPart(index) {
        if (index >= this.test.parts.length) {
            // throw new Error("Cannot show part index " + index + ", only " + this.parts.length + " parts available.");
            return false;
        }
        this.currentPartIndex = index;
        this.previousPart = this.currentPart;
        this.currentPart = this.test.parts[index];
        return true;
    }

    onPartComplete() {
        if (this.mediaRecorder) {
            this.audioDetector.removeEventListener("audio.silent", this.onSilence);
        }
        this.answeredAt = document.timeline.currentTime;
        this.send({
            event: "part.complete",
            partIndex: this.currentPartIndex,
            partId: this.currentPart.id,
            duration: this.answerDuration(this.answeredAt),
        });
        this.clearPartTimeout();
        const canShow = this.setPart(this.currentPartIndex + 1);

        if (canShow) {
            console.log("Part complete, showing next part");
            this.startTestPartOutro();
        } else {
            console.log("Part complete, no more parts");
            this.onTestComplete();
        }
    }

    // The teacher skips the rest of the current part
    skipPart() {
        this.instructionRunner?.skipToEnd();
        this.domElements.interruptSound();
        this.onPartComplete();
    }

    // ---- Questions ----

    sendQuestionDisplayed() {
        this.send({
            event: "question.displayed",
            partIndex: this.currentPartIndex,
            partId: this.currentPart.id,
            questionIndex: this.currentQuestionIndex,
            questionId: this.currentQuestion.id,
            practice: this.isPracticing,
        });
    }

    setQuestion(isPracticing, questionIndex) {
        this.currentQuestionIndex = questionIndex;
        this.isPracticing = isPracticing;
        const questions = isPracticing
            ? this.currentPart.practice
            : this.currentPart.questions;
        if (questionIndex >= questions.length) {
            //throw new Error("Cannot show question index " + index + ", only " + questions.length + " questions available.")
            return false;
        }
        this.currentQuestion = questions[questionIndex];

        this.student.currentQuestionIndex = this.currentQuestionIndex;
        this.student.currentPartIndex = this.currentPartIndex;

        return true;
    }

    async showNextQuestion(outOfTime = false) {
        const canShow = await this.showQuestion(
            this.isPracticing,
            this.currentQuestionIndex + 1,
            outOfTime,
        );
        return canShow;
    }

    setRepeatDestination(data) {
        this.repeatQuestionIndex = data;
    }

    repeat() {
        this.showQuestion(
            this.isPracticing,
            this.repeatQuestionIndex !== null
                ? this.repeatQuestionIndex
                : this.currentQuestionIndex,
        );
    }

    setStudentHeader() {
        if (
            this.currentQuestion.instruction_sequence &&
            this.currentQuestion.continueWhenInstructionIsComplete != false
        ) {
            this.domElements.setStudentHeader('<i class="ph ph-ear"></i>');
        } else if (this.isPracticing) {
            this.domElements.setStudentHeader('<i class="ph ph-pencil-line"></i>');
        } else {
            this.domElements.hideStudentHeader();
        }
    }

    runInstructions(onCompleted = () => {}) {
        console.log("---------------------------------------------");
        console.log(
            "Starting instruction sequence: ",
            this.currentQuestion.instruction_sequence,
        );
        this.showingInstructions = true;
        this.endedInstructions = false;
        this.send({ event: "instructions.started" });
        this.updateNextButtonClass();
        this.domElements.lockInput();
        this.domElements.toggleReplayInstructionsButton(false);
        this.domElements.toggleBodyClass("show-instructions", true);

        const instructionRunner = new InstructionSequenceRunner(
            this,
            this.currentQuestion.instruction_sequence.instructions,
            this.domElements,
            this.audioContext,
        );
        this.instructionRunner = instructionRunner;

        if (this.domElements.skipInstructionButton) {
            this.domElements.skipInstructionButton.addEventListener("click", () => {
                instructionRunner.skip();
            });
            this.domElements.skipAllInstructionsButton.addEventListener("click", () => {
                instructionRunner.skipToEnd();
            });
            this.domElements.skipInstructionButton.style.display = "block";
            this.domElements.skipAllInstructionsButton.style.display = "block";
        }

        return instructionRunner.run().then(() => {
            if (this.instructionRunner !== instructionRunner) {
                return;
            }
            this.domElements.unlockInput();
            this.domElements.toggleReplayInstructionsButton(
                this.currentQuestion.allowReplayingInstructionSequence,
            );
            if (this.domElements.skipInstructionButton) {
                this.domElements.skipInstructionButton.style.display = "none";
                this.domElements.skipAllInstructionsButton.style.display = "none";
            }
            this.endedInstructions = true;
            this.showingInstructions = false;
            this.updateNextButtonClass();
            this.send({ event: "instructions.completed" });
            onCompleted();
            if (this.currentQuestion.advanceAutomatically) {
                this.showNextQuestion();
            }
            if (this.currentQuestion.continueWhenInstructionIsComplete) {
                this.domElements.enableNextButton();
            }
            // DEBUG only: Make sure that the "next" button is always shown after
            // a skipped instruction sequence
            if (instructionRunner.skipAll) {
                this.domElements.toggleNextButton(true);
            }
        });
    }

    clearTimeout() {
        if (this.questionTimeoutId) {
            clearTimeout(this.questionTimeoutId);
            this.questionTimeoutId = null;
        }
    }
    clearPartTimeout() {
        if (this.partTimeoutId) {
            clearTimeout(this.partTimeoutId);
            this.partTimeoutId = null;
        }
    }
    clearReminder() {
        if (this.questionReminderId) {
            clearTimeout(this.questionReminderId);
            this.questionReminderId = null;
        }
    }

    setupPartTimeout() {
        console.log("Setting up part timeout");
        this.partTimeoutId = setTimeout(() => {
            this.onPartTimeout();
        }, this.currentPart.timeout);
    }

    setupReminder() {
        if (Number(this.currentQuestion.timeout) > 1) {
            this.clearTimeout();
            this.questionTimeoutId = setTimeout(() => {
                this.onQuestionComplete(this.currentQuestion, true);
            }, this.currentQuestion.timeout);
        }
        if (Number(this.currentQuestion.reminder) > 1) {
            this.clearReminder();
            this.scheduleReminder(this.currentQuestion.reminder);
        }
    }

    restartReminder(e) {
        if (this.questionReminderId == null || !e.target.closest("button")) {
            return;
        }
        this.domElements.interruptSound();
        this.clearReminder();
        this.scheduleReminder(this.currentQuestion.reminder);
    }

    scheduleReminder(delay) {
        const reminderId = setTimeout(async () => {
            console.log("Playing reminder sound", this.currentQuestion.reminderSource);
            await this.domElements.playSound(
                this.currentQuestion.reminderSource,
                this.audioContext,
                "drop",
            );
            if (this.questionReminderId !== reminderId) {
                // Cleared or restarted while the sound was playing.
                return;
            }
            if (Number(this.currentQuestion.reminderInterval) > 1) {
                this.scheduleReminder(this.currentQuestion.reminderInterval);
            } else {
                this.questionReminderId = null;
            }
        }, delay);
        this.questionReminderId = reminderId;
    }
}
