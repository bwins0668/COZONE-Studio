/* COZONE MSE recorder hook (P6). Patches MediaSource/SourceBuffer along the prototype chain,
   records appendBuffer payloads (init segments cached and re-sent so a mid-stream recording is
   playable), and reports 512KB base64 chunks. Messages are untrusted page input; the native side
   bounds total bytes (2GB) and validates every chunk. Original implementation; the hook targets
   and init-recognition rules are protocol facts observed in an AGPL-3.0 reference, no code ported. */
(() => {
    "use strict";
    const TOKEN = __OG_MSE_TOKEN_JSON__;
    const PREFIX = "__COZONE_MSE_V1__";
    const MAX_SEGMENT = 1.5 * 1024 * 1024;   // raw bytes per append reported whole (base64 ~2MB)
    const MAX_INIT = 4 * 1024 * 1024;
    const log = console.info.bind(console);
    const frameKey = Math.random().toString(36).slice(2, 10);
    let nextId = 0;
    let session = 0;
    let stopped = false;
    const tracked = new WeakMap();

    function post(message) {
        if (stopped) return;
        try { log(PREFIX + JSON.stringify(Object.assign({ v: 1, token: TOKEN, page: String(location.href).slice(0, 8192) }, message))); }
        catch (_) { /* console is page-controlled */ }
    }

    function bytesOf(data) {
        if (data instanceof ArrayBuffer) return new Uint8Array(data);
        if (ArrayBuffer.isView(data)) return new Uint8Array(data.buffer, data.byteOffset, data.byteLength);
        return null;
    }

    function isInit(u8) {
        if (!u8 || u8.length < 8) return false;
        const tag = String.fromCharCode(u8[4], u8[5], u8[6], u8[7]);
        if (tag === "ftyp" || tag === "moov") return true;
        return u8[0] === 0x1a && u8[1] === 0x45 && u8[2] === 0xdf && u8[3] === 0xa3;
    }

    function b64(u8) {
        let binary = "";
        const step = 0x8000;
        for (let i = 0; i < u8.length; i += step) {
            binary += String.fromCharCode.apply(null, u8.subarray(i, i + step));
        }
        return btoa(binary);
    }

    function send(info, u8) {
        // One message per append payload (whole), so init recognition sees the full segment.
        if (u8.length > MAX_SEGMENT) return;     // oversized segment: skip (native side bounds total)
        post({ type: "data", sb: info.id, mime: info.mime, seq: info.seq++, data: b64(u8) });
    }

    function onAppend(info, data) {
        const u8 = bytesOf(data);
        if (!u8 || !u8.length) return;
        if (isInit(u8)) {
            if (u8.length <= MAX_INIT) info.init = u8.slice();
            if (session !== 0 && info.session !== session) {
                info.session = session;
                if (info.init) send(info, info.init);   // re-send cached init: playable from mid-stream
            }
            if (session !== 0) send(info, u8);
            return;
        }
        if (session === 0) return;
        if (info.session !== session) {
            info.session = session;
            if (info.init) send(info, info.init);
        }
        send(info, u8);
    }

    function owner(proto, name) {
        let cur = proto;
        while (cur) {
            if (Object.prototype.hasOwnProperty.call(cur, name)) return cur;
            cur = Object.getPrototypeOf(cur);
        }
        return null;
    }

    function track(sb, mime) {
        const info = { id: frameKey + "-" + (nextId++), mime: mime || "", seq: 0, session: 0, init: null };
        tracked.set(sb, info);
        post({ type: "sb", sb: info.id, mime: info.mime, title: String(document.title).slice(0, 256) });
        const proto = Object.getPrototypeOf(sb);
        const appendOwner = owner(proto, "appendBuffer");
        if (appendOwner && !appendOwner.__cozoneMSE) {
            const original = appendOwner.appendBuffer;
            appendOwner.appendBuffer = function (data) {
                original.call(this, data);          // call first: a throwing append (QuotaExceeded) is not recorded
                const mine = tracked.get(this);
                if (mine) onAppend(mine, data);
            };
            appendOwner.__cozoneMSE = true;
        }
        const changeOwner = owner(proto, "changeType");
        if (changeOwner && !changeOwner.__cozoneMSEChange) {
            const originalChange = changeOwner.changeType;
            changeOwner.changeType = function (mime) {
                originalChange.call(this, mime);
                const mine = tracked.get(this);
                if (mine) {
                    mine.mime = mime || "";
                    mine.init = null;               // new codec: old init invalid, await a fresh one
                    mine.session = 0;
                    post({ type: "sb", sb: mine.id, mime: mine.mime, title: String(document.title).slice(0, 256) });
                }
            };
            changeOwner.__cozoneMSEChange = true;
        }
        return info;
    }

    function patchSourceBuffer(cls) {
        if (typeof cls !== "function" || !cls.prototype || cls.prototype.__cozoneMS) return;
        const addOwner = owner(cls.prototype, "addSourceBuffer");
        if (!addOwner) return;
        const original = addOwner.addSourceBuffer;
        addOwner.addSourceBuffer = function (mime) {
            const sb = original.call(this, mime);
            try { track(sb, mime); } catch (_) { /* track failure must not break playback */ }
            return sb;
        };
        cls.prototype.__cozoneMS = true;
    }

    try {
        patchSourceBuffer(window.MediaSource);
        patchSourceBuffer(window.ManagedMediaSource);
        patchSourceBuffer(window.WebKitMediaSource);
        Object.defineProperty(window, "__cozoneMSESetRecord", {
            configurable: true,
            value: (n) => { session = Number(n) || 0; }
        });
        Object.defineProperty(window, "__cozoneMSEStop", {
            configurable: true,
            value: () => { stopped = true; session = 0; }
        });
    } catch (_) { /* hook is optional; playback never depends on it */ }
})();