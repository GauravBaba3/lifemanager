/**
 * Phase 12 Milestone 1: Real-Device Accelerometer, Wake Lock & GPS Permission Prototype
 * Evaluates foreground DeviceMotion peak detection, Hand vs Pocket presets, HTTPS/permission
 * constraints, screen-lock / app-switch throttling, and manual fallback diagnostics.
 */
(function () {
  const PRESETS = {
    HAND: { label: 'In Hand', threshold: 1.15, minStepMs: 320, alpha: 0.84, beta: 0.42 },
    POCKET: { label: 'In Pocket', threshold: 1.45, minStepMs: 340, alpha: 0.88, beta: 0.35 },
  };

  class StepSignalProcessor {
    constructor(opts) {
      const cfg = opts || PRESETS.HAND;
      this.alpha = cfg.alpha || 0.85;
      this.beta = cfg.beta || 0.40;
      this.threshold = cfg.threshold || 1.15;
      this.minStepMs = cfg.minStepMs || 320;
      this.reset();
    }

    reset() {
      this.gravityEst = 9.81;
      this.initializedGravity = false;
      this.smoothedLinear = 0;
      this.prevLinear = 0;
      this.prevPrevLinear = 0;
      this.lastStepTs = -Infinity;
      this.steps = 0;
      this.sampleCount = 0;
      this.lastPeakLinear = 0;
    }

    configure(params) {
      if (typeof params.alpha === 'number') this.alpha = params.alpha;
      if (typeof params.beta === 'number') this.beta = params.beta;
      if (typeof params.threshold === 'number') this.threshold = params.threshold;
      if (typeof params.minStepMs === 'number') this.minStepMs = params.minStepMs;
    }

    /**
     * Feeds one (x, y, z) acceleration frame in m/s^2 at timestamp `tsMs`.
     * Uses exponential low-pass gravity isolation + linear smoothing + 3-point local crest peak detection.
     */
    processSample(x, y, z, tsMs) {
      const mag = Math.sqrt((x * x) + (y * y) + (z * z));
      if (!Number.isFinite(mag)) return { stepped: false, linear: 0, magnitude: 0 };

      if (!this.initializedGravity) {
        this.gravityEst = mag;
        this.initializedGravity = true;
      } else {
        this.gravityEst = (this.alpha * this.gravityEst) + ((1 - this.alpha) * mag);
      }

      const rawLinear = Math.abs(mag - this.gravityEst);
      this.smoothedLinear = (this.beta * this.smoothedLinear) + ((1 - this.beta) * rawLinear);
      this.sampleCount += 1;

      let stepped = false;
      const isLocalPeak = this.prevLinear > this.prevPrevLinear && this.prevLinear >= this.smoothedLinear;
      const passesThreshold = this.prevLinear >= this.threshold;
      const passesCooldown = (tsMs - this.lastStepTs) >= this.minStepMs;

      if (this.sampleCount >= 3 && isLocalPeak && passesThreshold && passesCooldown) {
        this.steps += 1;
        this.lastStepTs = tsMs;
        this.lastPeakLinear = this.prevLinear;
        stepped = true;
      }

      this.prevPrevLinear = this.prevLinear;
      this.prevLinear = this.smoothedLinear;

      return {
        stepped,
        magnitude: mag,
        gravity: this.gravityEst,
        rawLinear,
        linear: this.smoothedLinear,
      };
    }
  }

  document.addEventListener('DOMContentLoaded', () => {
    const cfgEl = document.getElementById('steps-proto-config');
    if (!cfgEl) return;

    let protoConfig = {};
    try {
      protoConfig = JSON.parse(cfgEl.textContent);
    } catch (e) {
      protoConfig = { stride_length_cm: 76.2, body_weight_kg: null, wake_lock_default: false };
    }

    const processor = new StepSignalProcessor(PRESETS.HAND);
    const state = {
      mode: 'HAND',
      running: false,
      countingActive: false,
      countdownTimer: null,
      sensorNoDataTimer: null,
      listening: false,
      motionFrames: 0,
      hasReceivedNonNullFrame: false,
      motionStartTs: null,
      lastSampleTs: null,
      hiddenSinceTs: null,
      suspensionEvents: 0,
      maxGapMs: 0,
      totalSuspendedMs: 0,
      wakeLockSentinel: null,
      wakeLockStatus: 'Not Requested',
      motionPermissionStatus: typeof DeviceMotionEvent === 'undefined'
        ? 'Unsupported'
        : (typeof DeviceMotionEvent.requestPermission === 'function' ? 'Permission Required (iOS)' : 'Auto / Browser-Managed'),
      gpsStatus: ('geolocation' in navigator) ? 'Idle (Not Tested)' : 'Unsupported',
      gpsAccuracyM: null,
      trials: {
        HAND: null,
        POCKET: null,
      },
      waveform: [],
      logs: [],
    };

    const el = (id) => document.getElementById(id);
    const els = {
      httpsBadge: el('proto-https-badge'),
      httpsHelp: el('proto-https-help'),
      dmApiBadge: el('proto-dm-badge'),
      permBadge: el('proto-perm-badge'),
      wakeBadge: el('proto-wake-badge'),
      gpsBadge: el('proto-gps-badge'),
      sensorStatus: el('proto-sensor-live-status'),
      stepCount: el('proto-step-count'),
      distancePreview: el('proto-distance-preview'),
      sampleRate: el('proto-sample-rate'),
      linearVal: el('proto-linear-val'),
      gravityVal: el('proto-gravity-val'),
      xyzVal: el('proto-xyz-val'),
      suspCount: el('proto-susp-count'),
      maxGap: el('proto-max-gap'),
      suspTotal: el('proto-susp-total'),
      thresholdSlider: el('proto-threshold-slider'),
      thresholdLabel: el('proto-threshold-label'),
      cooldownSlider: el('proto-cooldown-slider'),
      cooldownLabel: el('proto-cooldown-label'),
      delayToggle: el('proto-pocket-delay'),
      wakeToggle: el('proto-wake-lock-toggle'),
      modeHandBtn: el('proto-mode-hand'),
      modePocketBtn: el('proto-mode-pocket'),
      startBtn: el('proto-start-btn'),
      stopBtn: el('proto-stop-btn'),
      resetBtn: el('proto-reset-btn'),
      permBtn: el('proto-request-perm-btn'),
      gpsBtn: el('proto-test-gps-btn'),
      simStepBtn: el('proto-sim-burst-btn'),
      manualInput: el('proto-manual-steps'),
      manualResult: el('proto-manual-result'),
      actualInput: el('proto-actual-steps-input'),
      saveTrialBtn: el('proto-save-trial-btn'),
      handResult: el('proto-hand-trial-summary'),
      pocketResult: el('proto-pocket-trial-summary'),
      logList: el('proto-event-log'),
      canvas: el('proto-wave-canvas'),
      exportBox: el('proto-export-preview'),
      copyExportBtn: el('proto-copy-report-btn'),
      downloadExportBtn: el('proto-download-report-btn'),
    };

    function appendLog(msg) {
      const ts = new Date().toLocaleTimeString();
      const entry = `[${ts}] ${msg}`;
      state.logs.unshift(entry);
      if (state.logs.length > 35) state.logs.pop();
      if (els.logList) {
        els.logList.textContent = '';
        state.logs.forEach((line) => {
          const row = document.createElement('div');
          row.className = 'text-xs text-muted';
          row.style.cssText = 'padding: 0.25rem 0; border-bottom: 1px solid var(--border-subtle); font-family: monospace;';
          row.textContent = line;
          els.logList.appendChild(row);
        });
      }
    }

    function computeDistanceKm(steps) {
      const stride = Number(protoConfig.stride_length_cm || 76.2);
      return ((Math.max(0, steps) * stride) / 100000);
    }

    function computeCalories(steps) {
      const weight = protoConfig.body_weight_kg ? Number(protoConfig.body_weight_kg) : null;
      if (!weight) return null;
      const distKm = computeDistanceKm(steps);
      // Standard walking energy estimate (~0.75 kcal per kg per km)
      return distKm * weight * 0.75;
    }

    function setBadge(node, text, cls) {
      if (!node) return;
      node.textContent = text;
      node.className = `badge ${cls}`;
    }

    function renderCapabilityChecks() {
      const secure = Boolean(window.isSecureContext);
      if (secure) {
        setBadge(els.httpsBadge, `Secure (${location.protocol})`, 'badge-success');
        if (els.httpsHelp) {
          els.httpsHelp.textContent = 'Secure context verified: browser sensor APIs are permitted when hardware exists.';
        }
      } else {
        setBadge(els.httpsBadge, `Insecure (${location.protocol})`, 'badge-danger');
        if (els.httpsHelp) {
          els.httpsHelp.textContent = 'WARNING: Non-HTTPS origin detected. Mobile browsers block DeviceMotion, Geolocation, and Wake Lock over plain HTTP LAN IPs. Use HTTPS or adb reverse localhost.';
        }
      }

      const hasDM = typeof DeviceMotionEvent !== 'undefined';
      const hasAccel = typeof Accelerometer !== 'undefined';
      if (hasDM && hasAccel) {
        setBadge(els.dmApiBadge, 'DeviceMotion + Accelerometer API Present', 'badge-primary');
      } else if (hasDM) {
        setBadge(els.dmApiBadge, 'DeviceMotion API Present (No Generic Sensor)', 'badge-primary');
      } else {
        setBadge(els.dmApiBadge, 'Unsupported in Browser', 'badge-danger');
      }

      const permCls = state.motionPermissionStatus === 'Granted'
        ? 'badge-success'
        : (state.motionPermissionStatus === 'Denied' ? 'badge-danger' : 'badge-warning');
      setBadge(els.permBadge, state.motionPermissionStatus, permCls);
      setBadge(els.wakeBadge, state.wakeLockStatus, state.wakeLockStatus.startsWith('Active') ? 'badge-success' : 'badge-secondary');
      setBadge(els.gpsBadge, state.gpsStatus, state.gpsAccuracyM !== null ? 'badge-success' : 'badge-secondary');
    }

    function updateMetricsUi() {
      if (els.stepCount) els.stepCount.textContent = String(processor.steps);
      const km = computeDistanceKm(processor.steps);
      const kcal = computeCalories(processor.steps);
      if (els.distancePreview) {
        els.distancePreview.textContent = kcal !== null
          ? `${km.toFixed(3)} km · ~${kcal.toFixed(1)} kcal`
          : `${km.toFixed(3)} km · Set body weight in Profile for kcal estimate`;
      }
      if (els.suspCount) els.suspCount.textContent = String(state.suspensionEvents);
      if (els.maxGap) els.maxGap.textContent = `${(state.maxGapMs / 1000).toFixed(2)}s`;
      if (els.suspTotal) els.suspTotal.textContent = `${(state.totalSuspendedMs / 1000).toFixed(1)}s`;
      updateExportPreview();
    }

    function drawWaveform() {
      const canvas = els.canvas;
      if (!canvas) return;
      const ctx = canvas.getContext('2d');
      if (!ctx) return;

      const w = canvas.width;
      const h = canvas.height;
      ctx.clearRect(0, 0, w, h);

      // Threshold dashed guide line
      const maxScale = 4.0;
      const thY = h - Math.min(h - 4, (processor.threshold / maxScale) * (h - 8));
      ctx.strokeStyle = '#EF4444';
      ctx.setLineDash([4, 4]);
      ctx.lineWidth = 1;
      ctx.beginPath();
      ctx.moveTo(0, thY);
      ctx.lineTo(w, thY);
      ctx.stroke();
      ctx.setLineDash([]);

      if (state.waveform.length < 2) return;
      ctx.strokeStyle = '#3B82F6';
      ctx.lineWidth = 2;
      ctx.beginPath();
      const stepX = w / Math.max(1, state.waveform.length - 1);
      state.waveform.forEach((val, idx) => {
        const x = idx * stepX;
        const y = h - Math.min(h - 4, (val / maxScale) * (h - 8));
        if (idx === 0) ctx.moveTo(x, y);
        else ctx.lineTo(x, y);
      });
      ctx.stroke();
    }

    function updateManualFallback() {
      if (!els.manualInput || !els.manualResult) return;
      const rawVal = parseInt(els.manualInput.value || '0', 10);
      const safeSteps = Number.isFinite(rawVal) && rawVal > 0 ? rawVal : 0;
      const km = computeDistanceKm(safeSteps);
      const kcal = computeCalories(safeSteps);
      els.manualResult.textContent = kcal !== null
        ? `Manual Fallback Preview: ${safeSteps.toLocaleString()} steps = ${km.toFixed(3)} km (~${kcal.toFixed(1)} kcal)`
        : `Manual Fallback Preview: ${safeSteps.toLocaleString()} steps = ${km.toFixed(3)} km (add Body Weight in Profile to preview calories)`;
    }

    function buildBenchmarkReport() {
      return {
        timestamp: new Date().toISOString(),
        secure_context: Boolean(window.isSecureContext),
        protocol: location.protocol,
        user_agent: navigator.userAgent,
        profile_stride_cm: protoConfig.stride_length_cm,
        profile_weight_kg: protoConfig.body_weight_kg,
        motion_permission: state.motionPermissionStatus,
        wake_lock_status: state.wakeLockStatus,
        gps_status: state.gpsStatus,
        gps_accuracy_meters: state.gpsAccuracyM,
        live_sensor_frames_received: state.motionFrames,
        has_hardware_motion: state.hasReceivedNonNullFrame,
        suspensions_detected: state.suspensionEvents,
        max_sensor_gap_ms: Math.round(state.maxGapMs),
        total_suspended_ms: Math.round(state.totalSuspendedMs),
        current_preset: state.mode,
        threshold_ms2: processor.threshold,
        cooldown_ms: processor.minStepMs,
        trials: state.trials,
      };
    }

    function updateExportPreview() {
      if (!els.exportBox) return;
      els.exportBox.value = JSON.stringify(buildBenchmarkReport(), null, 2);
    }

    function selectMode(mode) {
      state.mode = mode;
      const preset = PRESETS[mode] || PRESETS.HAND;
      processor.configure(preset);
      if (els.thresholdSlider) els.thresholdSlider.value = String(preset.threshold);
      if (els.thresholdLabel) els.thresholdLabel.textContent = `${preset.threshold.toFixed(2)} m/s²`;
      if (els.cooldownSlider) els.cooldownSlider.value = String(preset.minStepMs);
      if (els.cooldownLabel) els.cooldownLabel.textContent = `${preset.minStepMs} ms`;
      if (els.modeHandBtn) els.modeHandBtn.className = mode === 'HAND' ? 'btn btn-primary btn-sm' : 'btn btn-secondary btn-sm';
      if (els.modePocketBtn) els.modePocketBtn.className = mode === 'POCKET' ? 'btn btn-primary btn-sm' : 'btn btn-secondary btn-sm';
      appendLog(`Switched preset to ${preset.label} (threshold=${preset.threshold} m/s², cooldown=${preset.minStepMs}ms)`);
      updateExportPreview();
    }

    function handleMotionEvent(evt) {
      if (!state.running) return;
      const acc = evt.accelerationIncludingGravity || evt.acceleration;
      if (!acc || acc.x === null || acc.y === null || acc.z === null) {
        return;
      }

      const nowMs = performance.now();
      state.motionFrames += 1;
      state.hasReceivedNonNullFrame = true;

      if (state.sensorNoDataTimer) {
        clearTimeout(state.sensorNoDataTimer);
        state.sensorNoDataTimer = null;
        if (els.sensorStatus) {
          setBadge(els.sensorStatus, 'Receiving Live Accelerometer Frames', 'badge-success');
        }
      }

      if (state.lastSampleTs !== null) {
        const dt = nowMs - state.lastSampleTs;
        if (dt > state.maxGapMs) state.maxGapMs = dt;
        if (dt > 1500) {
          state.suspensionEvents += 1;
          state.totalSuspendedMs += dt;
          appendLog(`Sensor gap / suspension detected (${(dt / 1000).toFixed(2)}s)`);
        }
      }
      state.lastSampleTs = nowMs;

      if (state.motionStartTs && state.motionFrames % 5 === 0 && els.sampleRate) {
        const elapsedSec = Math.max(0.1, (nowMs - state.motionStartTs) / 1000);
        els.sampleRate.textContent = `${(state.motionFrames / elapsedSec).toFixed(1)} Hz`;
      }

      if (!state.countingActive) return;

      const x = Number(acc.x || 0);
      const y = Number(acc.y || 0);
      const z = Number(acc.z || 0);
      const out = processor.processSample(x, y, z, nowMs);

      if (els.xyzVal) els.xyzVal.textContent = `(${x.toFixed(2)}, ${y.toFixed(2)}, ${z.toFixed(2)})`;
      if (els.gravityVal) els.gravityVal.textContent = `${out.gravity.toFixed(2)} m/s²`;
      if (els.linearVal) els.linearVal.textContent = `${out.linear.toFixed(2)} m/s²`;

      state.waveform.push(out.linear);
      if (state.waveform.length > 90) state.waveform.shift();
      drawWaveform();

      if (out.stepped) {
        updateMetricsUi();
      }
    }

    async function acquireWakeLockIfRequested() {
      if (!els.wakeToggle || !els.wakeToggle.checked) return;
      if (!('wakeLock' in navigator)) {
        state.wakeLockStatus = 'Unsupported by Browser';
        renderCapabilityChecks();
        return;
      }
      try {
        state.wakeLockSentinel = await navigator.wakeLock.request('screen');
        state.wakeLockStatus = 'Active (Screen Kept On)';
        state.wakeLockSentinel.addEventListener('release', () => {
          state.wakeLockStatus = 'Released (Screen Locked / Hidden)';
          renderCapabilityChecks();
          appendLog('Wake Lock released by OS/Browser (screen lock or tab backgrounded).');
        });
        appendLog('Screen Wake Lock acquired.');
      } catch (err) {
        state.wakeLockStatus = `Blocked (${err.name || 'Error'})`;
        appendLog(`Wake Lock failed: ${err.message || err.name}`);
      }
      renderCapabilityChecks();
    }

    function releaseWakeLock() {
      if (state.wakeLockSentinel) {
        state.wakeLockSentinel.release().catch(() => {});
        state.wakeLockSentinel = null;
      }
      state.wakeLockStatus = 'Released';
      renderCapabilityChecks();
    }

    async function requestMotionPermission() {
      if (typeof DeviceMotionEvent === 'undefined') {
        state.motionPermissionStatus = 'Unsupported';
        renderCapabilityChecks();
        return;
      }
      if (typeof DeviceMotionEvent.requestPermission === 'function') {
        try {
          const resp = await DeviceMotionEvent.requestPermission();
          state.motionPermissionStatus = resp === 'granted' ? 'Granted' : 'Denied';
          appendLog(`iOS DeviceMotionEvent.requestPermission() returned: ${resp}`);
        } catch (err) {
          state.motionPermissionStatus = 'Error / Insecure Origin';
          appendLog(`Permission error: ${err.message || err}`);
        }
      } else {
        state.motionPermissionStatus = 'Not Required (Non-iOS)';
        appendLog('DeviceMotionEvent.requestPermission() not needed in this browser.');
      }
      renderCapabilityChecks();
    }

    function startPrototype() {
      if (state.running) return;
      if (state.countdownTimer) clearInterval(state.countdownTimer);
      if (state.sensorNoDataTimer) clearTimeout(state.sensorNoDataTimer);

      state.running = true;
      state.motionStartTs = performance.now();
      state.lastSampleTs = null;
      state.motionFrames = 0;

      if (!state.listening && typeof window.addEventListener === 'function') {
        window.addEventListener('devicemotion', handleMotionEvent);
        state.listening = true;
      }

      acquireWakeLockIfRequested();

      // Detect absent hardware sensors or blocked desktop environments transparently
      state.sensorNoDataTimer = setTimeout(() => {
        if (state.running && !state.hasReceivedNonNullFrame) {
          setBadge(els.sensorStatus, 'No Sensor Frames Received — Use Manual Fallback / Phone', 'badge-warning');
          appendLog('No DeviceMotion telemetry received after 1.8s (expected on desktop/headless browser without accelerometer). Use Manual Fallback or test on a phone over HTTPS.');
        }
      }, 1800);

      const useDelay = Boolean(els.delayToggle && els.delayToggle.checked);
      if (useDelay) {
        let secs = 5;
        state.countingActive = false;
        setBadge(els.sensorStatus, `Countdown: Place phone in pocket (${secs}s)...`, 'badge-primary');
        appendLog('5s countdown started before active counting...');
        state.countdownTimer = setInterval(() => {
          secs -= 1;
          if (!state.running) {
            clearInterval(state.countdownTimer);
            return;
          }
          if (secs > 0) {
            setBadge(els.sensorStatus, `Countdown: Place phone in pocket (${secs}s)...`, 'badge-primary');
          } else {
            clearInterval(state.countdownTimer);
            state.countdownTimer = null;
            state.countingActive = true;
            setBadge(els.sensorStatus, state.hasReceivedNonNullFrame ? 'Receiving Live Accelerometer Frames' : 'Listening (Awaiting Motion Sensor)', 'badge-success');
            appendLog(`Active step counting began (${state.mode} mode).`);
          }
        }, 1000);
      } else {
        state.countingActive = true;
        setBadge(els.sensorStatus, 'Listening (Probing Sensor)...', 'badge-primary');
        appendLog(`Started prototype detection (${state.mode} mode).`);
      }

      if (els.startBtn) els.startBtn.disabled = true;
      if (els.stopBtn) els.stopBtn.disabled = false;
    }

    function stopPrototype() {
      state.running = false;
      state.countingActive = false;
      if (state.countdownTimer) clearInterval(state.countdownTimer);
      if (state.sensorNoDataTimer) clearTimeout(state.sensorNoDataTimer);
      releaseWakeLock();
      setBadge(els.sensorStatus, 'Stopped', 'badge-secondary');
      appendLog(`Stopped listening. Recorded steps=${processor.steps}, frames=${state.motionFrames}, gaps=${state.suspensionEvents}.`);
      if (els.startBtn) els.startBtn.disabled = false;
      if (els.stopBtn) els.stopBtn.disabled = true;
      updateMetricsUi();
    }

    function resetPrototype() {
      stopPrototype();
      processor.reset();
      state.waveform = [];
      state.suspensionEvents = 0;
      state.maxGapMs = 0;
      state.totalSuspendedMs = 0;
      state.motionFrames = 0;
      state.hasReceivedNonNullFrame = false;
      if (els.sampleRate) els.sampleRate.textContent = '0.0 Hz';
      if (els.linearVal) els.linearVal.textContent = '0.00 m/s²';
      if (els.gravityVal) els.gravityVal.textContent = '9.81 m/s²';
      if (els.xyzVal) els.xyzVal.textContent = '(0.00, 0.00, 0.00)';
      drawWaveform();
      updateMetricsUi();
      appendLog('Prototype counters reset cleanly.');
    }

    function saveBenchmarkTrial() {
      const actual = parseInt((els.actualInput && els.actualInput.value) || '0', 10);
      if (!Number.isFinite(actual) || actual <= 0) {
        appendLog('Enter your actual counted step total (> 0) before recording a benchmark trial.');
        return;
      }
      const detected = processor.steps;
      const absErr = Math.abs(detected - actual);
      const errPct = (absErr / actual) * 100;
      const summary = {
        mode: state.mode,
        detected_steps: detected,
        actual_steps: actual,
        error_steps: detected - actual,
        error_percent: Number(errPct.toFixed(2)),
        suspensions: state.suspensionEvents,
        threshold_ms2: processor.threshold,
        cooldown_ms: processor.minStepMs,
        recorded_at: new Date().toISOString(),
      };
      state.trials[state.mode] = summary;
      const targetNode = state.mode === 'HAND' ? els.handResult : els.pocketResult;
      if (targetNode) {
        targetNode.textContent = `Detected ${detected} / Actual ${actual} (${errPct.toFixed(1)}% diff · ${state.suspensionEvents} pauses)`;
      }
      appendLog(`Saved ${state.mode} trial: detected=${detected}, actual=${actual}, diff=${errPct.toFixed(1)}%.`);
      updateExportPreview();
    }

    function runSyntheticWaveformTest(stepCount) {
      const count = stepCount || 10;
      let t = Number.isFinite(processor.lastStepTs)
        ? Math.max(performance.now(), processor.lastStepTs + processor.minStepMs + 60)
        : performance.now();
      const wasRunning = state.running;
      state.running = true;
      state.countingActive = true;
      for (let s = 0; s < count; s += 1) {
        // Simulate resting -> walking acceleration crest (~2.4 m/s^2 vertical impulse) -> valley
        const samples = [
          [0.1, 0.1, 9.81],
          [0.3, 0.4, 11.4],
          [0.4, 0.5, 12.8],
          [0.2, 0.2, 9.5],
          [0.0, 0.1, 9.81],
        ];
        samples.forEach((xyz) => {
          const out = processor.processSample(xyz[0], xyz[1], xyz[2], t);
          state.waveform.push(out.linear);
          if (state.waveform.length > 90) state.waveform.shift();
          t += 75;
        });
        t += Math.max(0, processor.minStepMs - 300);
      }
      state.running = wasRunning;
      state.countingActive = wasRunning;
      drawWaveform();
      updateMetricsUi();
      appendLog(`Processed ${count}-step synthetic DSP test waveform -> detector now shows ${processor.steps} steps.`);
    }

    // Track browser tab suspension / screen lock directly
    document.addEventListener('visibilitychange', () => {
      if (document.hidden) {
        state.hiddenSinceTs = performance.now();
        if (state.running) {
          appendLog('Document hidden (tab switch or screen lock) while prototype active.');
        }
      } else if (state.hiddenSinceTs !== null) {
        const pausedMs = performance.now() - state.hiddenSinceTs;
        state.hiddenSinceTs = null;
        if (state.running) {
          state.suspensionEvents += 1;
          state.totalSuspendedMs += pausedMs;
          if (pausedMs > state.maxGapMs) state.maxGapMs = pausedMs;
          appendLog(`Resumed after ${(pausedMs / 1000).toFixed(2)}s hidden/locked interval.`);
          acquireWakeLockIfRequested();
          updateMetricsUi();
        }
      }
    });

    if (els.modeHandBtn) els.modeHandBtn.addEventListener('click', () => selectMode('HAND'));
    if (els.modePocketBtn) els.modePocketBtn.addEventListener('click', () => selectMode('POCKET'));
    if (els.permBtn) els.permBtn.addEventListener('click', requestMotionPermission);
    if (els.startBtn) els.startBtn.addEventListener('click', startPrototype);
    if (els.stopBtn) els.stopBtn.addEventListener('click', stopPrototype);
    if (els.resetBtn) els.resetBtn.addEventListener('click', resetPrototype);
    if (els.saveTrialBtn) els.saveTrialBtn.addEventListener('click', saveBenchmarkTrial);
    if (els.simStepBtn) els.simStepBtn.addEventListener('click', () => runSyntheticWaveformTest(10));
    if (els.manualInput) els.manualInput.addEventListener('input', updateManualFallback);

    if (els.gpsBtn) {
      els.gpsBtn.addEventListener('click', () => {
        if (!('geolocation' in navigator)) {
          state.gpsStatus = 'Unsupported';
          renderCapabilityChecks();
          return;
        }
        state.gpsStatus = 'Requesting...';
        renderCapabilityChecks();
        navigator.geolocation.getCurrentPosition(
          (pos) => {
            state.gpsAccuracyM = pos && pos.coords ? Math.round(pos.coords.accuracy) : null;
            state.gpsStatus = state.gpsAccuracyM !== null
              ? (state.gpsAccuracyM <= 25 ? `Granted (±${state.gpsAccuracyM}m — Passes 25m Filter)` : `Granted (±${state.gpsAccuracyM}m — Exceeds 25m Filter)`)
              : 'Granted';
            renderCapabilityChecks();
            updateExportPreview();
            appendLog(`Ephemeral GPS accuracy check: ±${state.gpsAccuracyM}m (coordinates NOT stored or transmitted).`);
          },
          (err) => {
            state.gpsAccuracyM = null;
            state.gpsStatus = `Blocked / Error (${err.message || err.code})`;
            renderCapabilityChecks();
            updateExportPreview();
            appendLog(`GPS check unavailable: ${err.message || err.code}`);
          },
          { enableHighAccuracy: true, timeout: 8000, maximumAge: 0 }
        );
      });
    }

    if (els.thresholdSlider) {
      els.thresholdSlider.addEventListener('input', (e) => {
        const val = parseFloat(e.target.value);
        processor.configure({ threshold: val });
        if (els.thresholdLabel) els.thresholdLabel.textContent = `${val.toFixed(2)} m/s²`;
        drawWaveform();
        updateExportPreview();
      });
    }

    if (els.cooldownSlider) {
      els.cooldownSlider.addEventListener('input', (e) => {
        const val = parseInt(e.target.value, 10);
        processor.configure({ minStepMs: val });
        if (els.cooldownLabel) els.cooldownLabel.textContent = `${val} ms`;
        updateExportPreview();
      });
    }

    if (els.copyExportBtn && els.exportBox) {
      els.copyExportBtn.addEventListener('click', async () => {
        try {
          await navigator.clipboard.writeText(els.exportBox.value);
          appendLog('Copied benchmark JSON report to clipboard.');
        } catch (err) {
          els.exportBox.select();
          appendLog('Selected report text for manual copy.');
        }
      });
    }

    if (els.downloadExportBtn && els.exportBox) {
      els.downloadExportBtn.addEventListener('click', () => {
        const blob = new Blob([els.exportBox.value], { type: 'application/json' });
        const url = URL.createObjectURL(blob);
        const a = document.createElement('a');
        a.href = url;
        a.download = `steps-prototype-benchmark-${new Date().toISOString().slice(0, 10)}.json`;
        document.body.appendChild(a);
        a.click();
        a.remove();
        URL.revokeObjectURL(url);
      });
    }

    if (els.wakeToggle) {
      els.wakeToggle.checked = Boolean(protoConfig.wake_lock_default);
    }

    // Expose deterministic DSP instance on window solely for prototype diagnostics & automated QA
    window.StepsPrototypeEngine = { processor, runSyntheticWaveformTest, buildBenchmarkReport };

    selectMode('HAND');
    renderCapabilityChecks();
    updateMetricsUi();
    updateManualFallback();
    drawWaveform();
    appendLog('Prototype initialized cleanly. Ready for real-device or simulated DSP testing.');
  });
})();
