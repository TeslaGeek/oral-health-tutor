const assert = require("node:assert/strict");
const fs = require("node:fs");
const vm = require("node:vm");
const test = require("node:test");

function element() {
  return {
    children: [],
    style: {},
    dataset: {},
    appendChild(child) { this.children.push(child); },
    setAttribute(name, value) { this[name] = value; },
    addEventListener() {},
  };
}

function fixture(parts) {
  const log = element();
  const played = [];
  const requests = [];
  const cancel = [];
  let responseCount = 0;
  const window = {
    ORAL_INPUT_MODE: "voice",
    getOralConfig: () => ({ chatPostUrl: "/chat", ttsEndpoint: "/tts" }),
    AudioContext: class {
      state = "running";
      currentTime = 1;
      createBuffer(_channel, samples, rate) {
        return { duration: samples / rate, getChannelData: () => new Float32Array(samples) };
      }
      createBufferSource() {
        return {
          connect() {},
          start() { played.push("start"); },
          stop() { played.push("stop"); },
        };
      }
    },
  };
  const document = {
    readyState: "complete",
    getElementById: (id) => (id === "chat-log" ? log : null),
    querySelector: () => null,
    createElement: element,
  };
  const fetch = async (url, request) => {
    requests.push([url, JSON.parse(request.body)]);
    if (++responseCount === 1) {
      return { ok: true, json: async () => ({ ok: true, reply: "Synthetic reply." }) };
    }
    return {
      ok: true,
      body: {
        getReader: () => ({
          read: async () => parts.length
            ? { value: new TextEncoder().encode(parts.shift()), done: false }
            : { done: true },
          cancel: async () => cancel.push(true),
        }),
      },
    };
  };
  vm.runInNewContext(fs.readFileSync("website/static/oral_chat.js", "utf8"), {
    window, document, fetch, TextDecoder, atob,
    console: { log() { assert.fail("Unexpected payload logging"); } },
  });
  window.OralChat.prepareAudio();
  return { chat: window.OralChat, log, played, requests, cancel };
}

test("streams split audio frames and only sends the patient text", async () => {
  const f = fixture(['{"audio":', '"AAE="}\n{"status":"complete"}\n']);
  await f.chat.send("Synthetic question.");
  assert.deepEqual(f.requests[1], ["/tts", { text: "Synthetic reply." }]);
  assert.deepEqual(f.played, ["start"]);
  assert.deepEqual(f.cancel, [true]);
  assert.equal(f.log.children[1].children.length, 2);
});

for (const [scenario, frames] of [
  ["provider failure", ['{"status":"unavailable"}\n']],
  ["interrupted stream", ['{"audio":"AAE="}\n']],
]) {
  test(`${scenario} keeps the reply and announces the text fallback`, async () => {
    const f = fixture(frames);
    await f.chat.send("Synthetic question.");
    const [, text, notice] = f.log.children[1].children;
    assert.equal(text.textContent, "Synthetic reply.");
    assert.equal(notice.role, "status");
    assert.match(notice.textContent, /Audio is unavailable/);
    assert.deepEqual(f.played, scenario === "interrupted stream" ? ["start", "stop"] : []);
  });
}
