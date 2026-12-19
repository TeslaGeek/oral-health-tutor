(function () {
  if (window.__ORAL_CHAT_INITED) return;
  window.__ORAL_CHAT_INITED = true;

  function onReady(fn) {
    if (document.readyState === "loading") {
      document.addEventListener("DOMContentLoaded", fn);
    } else {
      fn();
    }
  }

  const cfg = (window.getOralConfig && window.getOralConfig()) || {};

  function getCsrfToken() {
    const el = document.querySelector('meta[name="csrf-token"]');
    return el ? el.getAttribute('content') : '';
  }

  let audioContext;
  const audioSources = new Set();

  function prepareAudio() {
    try {
      const AudioContext = window.AudioContext || window.webkitAudioContext;
      audioContext ||= new AudioContext();
      if (audioContext.state === "suspended") audioContext.resume().catch(() => {});
    } catch {
      // Voice can still submit a question and show the reply as text.
    }
  }

  function stopPatientAudio() {
    for (const source of audioSources) source.stop();
    audioSources.clear();
  }

  function isVoiceModeEnabled() {
    return (window.ORAL_INPUT_MODE || "text") === "voice";
  }

  async function playPatientAudio(text) {
    const endpoint = cfg.ttsEndpoint || window.ORAL_TTS_ENDPOINT;
    if (!endpoint || audioContext?.state !== "running") throw new Error("Audio unavailable");

    const resp = await fetch(endpoint, {
      method: "POST",
      headers: {
        "Content-Type": "application/json",
        "X-CSRFToken": getCsrfToken(),
        "X-CSRF-Token": getCsrfToken(),
      },
      body: JSON.stringify({ text }),
    });

    if (!resp.ok || !resp.body) throw new Error("Audio unavailable");
    const reader = resp.body.getReader();
    const decoder = new TextDecoder();
    let pending = "";
    let startAt = 0;
    try {
      while (true) {
        const { done, value } = await reader.read();
        if (done) throw new Error("Audio stream ended before completion");
        pending += decoder.decode(value, { stream: true });

        const lines = pending.split("\n");
        pending = lines.pop();
        for (const line of lines) {
          const frame = JSON.parse(line);
          if (frame.status === "complete" && startAt) return;
          if (!frame.audio) throw new Error("Audio unavailable");

          const bytes = Uint8Array.from(atob(frame.audio), (byte) => byte.charCodeAt(0));
          const pcm = new DataView(bytes.buffer);
          const buffer = audioContext.createBuffer(1, bytes.length / 2, 22050);
          const samples = buffer.getChannelData(0);
          for (let i = 0; i < samples.length; i++) {
            samples[i] = pcm.getInt16(i * 2, true) / 32768;
          }

          const source = audioContext.createBufferSource();
          source.buffer = buffer;
          source.connect(audioContext.destination);
          source.onended = () => {
            audioSources.delete(source);
            source.disconnect();
          };
          startAt = Math.max(startAt, audioContext.currentTime);
          source.start(startAt);
          startAt += buffer.duration;
          audioSources.add(source);
        }
      }
    } finally {
      await reader.cancel().catch(() => {});
    }
  }

  function showAudioNotice(reply) {
    if (!reply) return;
    const notice = document.createElement("div");
    notice.className = "small text-muted";
    notice.setAttribute("role", "status");
    notice.textContent = "Audio is unavailable. You can read the patient’s reply above.";
    reply.appendChild(notice);
    const log = getLogEl();
    log.scrollTop = log.scrollHeight;
  }

  function getLogEl() {
    return document.getElementById("chat-log");
  }

  function appendChat(role, text, meta) {
    const log = getLogEl();
    if (!log) return;

    const div = document.createElement("div");
    div.className = "mb-2";
    div.dataset.role = role;

    if (meta && meta.source) {
      div.dataset.source = meta.source;
    }

    const label = document.createElement("strong");
    label.textContent = (role === "user" ? "Student" : "Patient") + ": ";

    const span = document.createElement("span");
    span.textContent = text;

    div.appendChild(label);
    div.appendChild(span);
    log.appendChild(div);
    log.scrollTop = log.scrollHeight;
    return div;
  }

  function setTyping(show) {
    const indicator = document.getElementById("typing-indicator");
    if (!indicator) return;
    indicator.style.display = show ? "block" : "none";
  }

  async function postChatMessage(message, opts) {
    const chatPostUrl = cfg.chatPostUrl || window.ORAL_CHAT_POST_URL;
    const phase = cfg.currentPhase || window.ORAL_CURRENT_PHASE || 1;
    if (!chatPostUrl) {
      console.error("ORAL_CHAT_POST_URL not set");
      return { ok: false, error: "Chat not configured" };
    }

    const payload = {
      message,
      phase,
      ...(opts || {}),
    };

    const resp = await fetch(chatPostUrl, {
      method: "POST",
      headers: {
        "Content-Type": "application/json",
        "X-CSRFToken": getCsrfToken(),
        "X-CSRF-Token": getCsrfToken(),
      },
      body: JSON.stringify(payload),
    });

    const data = await resp.json().catch(() => ({}));
    if (!resp.ok) {
      return { ok: false, error: data.error || "Request failed" };
    }
    return data;
  }

  async function send(message, opts) {
    const sendBtn = document.getElementById("chat-send");
    const micBtn = document.getElementById("voice-btn");

    stopPatientAudio();
    appendChat("user", message, { source: (opts && opts.source) || "text" });

    if (sendBtn) sendBtn.disabled = true;
    if (micBtn) micBtn.disabled = true;
    setTyping(true);

    try {
      const data = await postChatMessage(message, opts);
      if (data.ok) {
        const reply = appendChat("assistant", data.reply, { source: "assistant" });
        if (isVoiceModeEnabled()) {
          try {
            await playPatientAudio(data.reply);
          } catch {
            stopPatientAudio();
            showAudioNotice(reply);
          }
        }
      } else {
        appendChat("assistant", "Sorry — something went wrong: " + (data.error || "unknown error"));
      }
      return data;
    } catch (e) {
      appendChat("assistant", "Sorry — network error.");
      return { ok: false, error: "network error" };
    } finally {
      setTyping(false);
      if (sendBtn) sendBtn.disabled = false;
      if (micBtn) micBtn.disabled = false;
    }
  }

  async function sendChatFromInput() {
    const input = document.getElementById("chat-input");
    if (!input) return;

    const msg = (input.value || "").trim();
    if (!msg) return;

    input.value = "";
    await send(msg, { source: "text" });
    input.focus();
  }

  // Expose a small API for voice to reuse
  window.OralChat = {
    appendChat,
    prepareAudio,
    setTyping,
    postChatMessage,
    send,
    sendChatFromInput,
  };

  onReady(() => {
    const log = getLogEl();
    if (log) log.scrollTop = log.scrollHeight;

    const sendBtn = document.getElementById("chat-send");
    if (sendBtn) sendBtn.addEventListener("click", sendChatFromInput);

    const chatInput = document.getElementById("chat-input");
    if (chatInput) {
      chatInput.addEventListener("keydown", (e) => {
        if (e.key === "Enter") {
          e.preventDefault();
          sendChatFromInput();
        }
      });
    }
  });
})();
