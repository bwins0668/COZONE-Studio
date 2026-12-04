/* COZONE's bounded, passive observer. Messages are untrusted page input. */
(() => {
    "use strict";
    const TOKEN = __OG_MEDIA_TOKEN_JSON__;
    const PREFIX = "__COZONE_MEDIA_V1__";
    const MAX_URL = 8192;
    const MAX_BODY = 131072;
    const MAX_NODES = 2048;
    const MAX_DEPTH = 12;
    const MAX_OUTPUT = 8 * 1024 * 1024;
    const MAX_HTML_BYTES = 6 * 1024 * 1024;
    const MAX_HTML_SCANS = 10;
    const MEDIA_SCAN_RX = /https?:(?:\\?\/){2}[^"'\s<>\\]+?\.(?:m3u8|mp4|m4v|mov|webm|mp3|m4a)(?:\?[^"'\s<>\\]*)?/gi;
    const seen = new Set();
    const warningSet = new Set();
    const pendingEvents = [];
    const pendingWarnings = [];
    const domJobs = [];
    const queuedRoots = new Set();
    const readers = new Set();
    const restorers = [];
    const scriptSignatures = new WeakMap();
    const xhrURLs = new WeakMap();
    const xhrListeners = new WeakMap();
    const nativeThen = Promise.prototype.then;
    const log = console.info.bind(console);
    const encoder = typeof TextEncoder === "function" ? new TextEncoder() : null;
    let stopped = false;
    let flushTimer = null;
    let domTimer = null;
    let outputBytes = 0;
    let bodyReads = 0;
    let mutationObserver = null;
    let performanceObserver = null;
    let htmlScans = 0;
    let htmlTimer = null;
    let autoplayDone = false;

    function later(fn, ms) {
        return setTimeout(() => { if (!stopped) fn(); }, ms);
    }

    function mimeValue(value) {
        return typeof value === "string" ? value.slice(0, 128).split(";", 1)[0].trim().toLowerCase() : "";
    }

    function kindFromMime(value) {
        const mime = mimeValue(value);
        if (/mpegurl|vnd\.apple\.mpegurl/.test(mime)) return "hls";
        if (mime === "application/dash+xml") return "dash";
        if (/^image\//.test(mime)) return "image";
        if (/^video\//.test(mime)) return "video";
        if (/^audio\//.test(mime)) return "audio";
        if (/vtt|ttml|subrip|subtitle/.test(mime)) return "subtitle";
        if (/pdf|msword|officedocument|ms-excel|ms-powerpoint|opendocument|rtf|epub/.test(mime)) return "document";
        return "";
    }

    function kindFromURL(value) {
        if (typeof value !== "string" || value.length > MAX_URL) return "";
        let path;
        try { path = new URL(value, document.baseURI).pathname.toLowerCase(); } catch (_) { return ""; }
        if (/\.m3u8?$/.test(path)) return "hls";
        if (/\.mpd$/.test(path)) return "dash";
        if (/\.(?:vtt|srt|ass|ssa|ttml|dfxp|sbv)$/.test(path)) return "subtitle";
        if (/\.(?:mp4|m4v|webm|mkv|mov|avi|mpg|mpeg|wmv|flv|ogv|3gp)$/.test(path)) return "video";
        if (/\.(?:mp3|m4a|aac|flac|opus|ogg|oga|wav|wma|aiff|alac)$/.test(path)) return "audio";
        if (/\.(?:png|jpe?g|gif|webp|avif|svg|bmp|tiff?|heic|heif|ico)$/.test(path)) return "image";
        if (/\.(?:pdf|docx?|pptx?|xlsx?|odt|ods|odp|rtf|epub)$/.test(path)) return "document";
        return "";
    }

    function scheduleFlush() {
        if (!stopped && flushTimer === null) flushTimer = later(flush, 100);
    }

    function warn(message) {
        if (stopped || warningSet.has(message) || warningSet.size >= 16) return;
        warningSet.add(message);
        pendingWarnings.push(message);
        scheduleFlush();
    }

    function byteLength(value) {
        // Each surrogate code unit contributes at most three UTF-8 bytes. The
        // fallback is conservative on older engines, never under-budgeting.
        return encoder ? encoder.encode(value).byteLength : value.length * 3;
    }

    function flush() {
        flushTimer = null;
        if (stopped || (!pendingEvents.length && !pendingWarnings.length)) return;
        let source = "";
        try { source = String(location.href).slice(0, MAX_URL); } catch (_) { /* inaccessible location */ }
        const payload = JSON.stringify({
            v: 1,
            token: TOKEN,
            source_url: source,
            events: pendingEvents.splice(0, 64),
            warnings: pendingWarnings.splice(0, 16)
        });
        const message = PREFIX + payload;
        const size = byteLength(message);
        if (size > MAX_OUTPUT - outputBytes) { stop(); return; }
        outputBytes += size;
        try { log(message); } catch (_) { /* console is page-controlled */ }
        if (pendingEvents.length || pendingWarnings.length) scheduleFlush();
    }

    function actualURL(value) {
        if (typeof value !== "string" || !value || value.length > MAX_URL) return "";
        const raw = value.trim();
        if (!raw || /[\u0000-\u0020\u007f]/.test(raw)) return "";
        if (/^blob:/i.test(raw)) {
            warn("blob");
            return "";
        }
        if (/^(?:data|file|javascript|about):/i.test(raw)) return "";
        try {
            const url = new URL(raw, document.baseURI);
            if (!/^https?:$/.test(url.protocol) || url.href.length > MAX_URL) return "";
            return url.href;
        } catch (_) { return ""; }
    }

    function candidate(value, kind, mime, title, evidence) {
        if (stopped) return;
        const url = actualURL(value);
        if (!url || seen.has(url)) return;
        if (seen.size >= 512) { warn("candidate_limit"); return; }
        seen.add(url);
        const cleanMime = mimeValue(mime);
        const inferred = kindFromMime(cleanMime) || kindFromURL(url) || kind || "";
        pendingEvents.push({
            url,
            kind: /^(?:image|video|audio|subtitle|document|hls|dash)$/.test(inferred) ? inferred : "",
            mime: cleanMime,
            title: typeof title === "string" ? title.slice(0, 256) : "",
            evidence
        });
        scheduleFlush();
    }

    function knownCandidate(value, evidence, mime) {
        if (typeof value !== "string" || value.length > MAX_URL) return;
        const kind = kindFromMime(mime) || kindFromURL(value);
        if (kind) candidate(value, kind, mime, "", evidence);
    }

    function pageTitle(node) {
        try { return (node.getAttribute("title") || document.title || "").slice(0, 256); } catch (_) { return ""; }
    }

    function srcset(value, title) {
        if (typeof value !== "string") return;
        const parts = value.slice(0, 32768).split(",", 32);
        for (const part of parts) candidate(part.trim().split(/\s+/, 1)[0], "image", "", title, "DOM");
    }

    function objectKind(value, fallback) {
        if (!value || typeof value !== "object" || Array.isArray(value)) return fallback;
        const mime = typeof value.encodingFormat === "string" ? value.encodingFormat : value.mimeType;
        const fromMime = kindFromMime(mime);
        if (fromMime) return fromMime;
        const type = value["@type"];
        const types = Array.isArray(type) ? type.slice(0, 8) : [type];
        for (const item of types) {
            if (typeof item !== "string") continue;
            if (/VideoObject$/i.test(item)) return "video";
            if (/AudioObject$/i.test(item)) return "audio";
            if (/ImageObject$/i.test(item)) return "image";
        }
        return fallback;
    }

    function keyKind(key, fallback) {
        if (/^(?:image|images|imageurl|thumbnail|thumbnailurl|poster|posterurl)$/i.test(key)) return "image";
        if (/^(?:video|videos|video_?url|play_?url|playbackurl)$/i.test(key)) return "video";
        if (/^(?:audio|audios|audio_?url)$/i.test(key)) return "audio";
        if (/^(?:subtitle|subtitles|subtitleurl|caption|captions|texttrack)$/i.test(key)) return "subtitle";
        if (/^hls(?:_?url)?$/i.test(key)) return "hls";
        if (/^dash(?:_?url)?$/i.test(key)) return "dash";
        return fallback;
    }

    function inspectJSON(text, evidence) {
        if (stopped || typeof text !== "string") return;
        if (text.length > MAX_BODY) { warn("metadata_limit"); return; }
        let value;
        try { value = JSON.parse(text); } catch (_) { return; }
        const stack = [{ value, depth: 0, kind: "", key: "" }];
        let count = 0;
        while (!stopped && stack.length && count++ < MAX_NODES) {
            const item = stack.pop();
            if (item.depth > MAX_DEPTH) continue;
            if (typeof item.value === "string") {
                const fromURL = kindFromURL(item.value);
                const kind = keyKind(item.key, item.kind);
                const mediaKey = /^(?:contenturl|downloadurl|manifest|manifesturl|url|src|file|uri)$/i.test(item.key);
                // JSON strings need URL syntax as well as a media context; a
                // label such as {video: "Trailer"} is not a source URL.
                const looksLikeURL = /^(?:https?:|\/|\.\.?\/)/i.test(item.value) || /[/.?]/.test(item.value);
                if (fromURL || (looksLikeURL && kind && (mediaKey || keyKind(item.key, "")))) {
                    candidate(item.value, fromURL || kind, "", "", evidence);
                }
                continue;
            }
            if (!item.value || typeof item.value !== "object" || item.depth === MAX_DEPTH) continue;
            const kind = objectKind(item.value, item.kind);
            if (Array.isArray(item.value)) {
                for (let i = Math.min(item.value.length, MAX_NODES - count, MAX_NODES - stack.length) - 1; i >= 0; i--) {
                    stack.push({ value: item.value[i], depth: item.depth + 1, kind, key: item.key });
                }
            } else {
                // A reviver is intentionally avoided; traversal has its own depth/node cap.
                let keys = 0;
                for (const key in item.value) {
                    if (!Object.prototype.hasOwnProperty.call(item.value, key)) continue;
                    if (++keys > MAX_NODES - count || stack.length >= MAX_NODES) break;
                    if (/cookie|header|authorization|password|secret|token|credential|formdata/i.test(key)) continue;
                    stack.push({ value: item.value[key], depth: item.depth + 1, kind: keyKind(key, kind), key });
                }
            }
        }
        if (stack.length) warn("metadata_limit");
    }

    function isDASH(text) {
        let offset = 0;
        function whitespace() {
            while (offset < text.length && /[ \t\r\n\uFEFF]/.test(text[offset])) offset++;
        }
        whitespace();
        if (text.startsWith("<?xml", offset)) {
            const end = text.indexOf("?>", offset + 5);
            if (end === -1) return false;
            offset = end + 2;
        }
        for (let comments = 0; comments < 16; comments++) {
            whitespace();
            if (!text.startsWith("<!--", offset)) break;
            const end = text.indexOf("-->", offset + 4);
            if (end === -1) return false;
            offset = end + 3;
        }
        whitespace();
        return /^<(?:[A-Za-z_][\w.-]*:)?MPD(?:\s|>)/.test(text.slice(offset, offset + 128));
    }

    function inspectManifest(text, url, mime, evidence) {
        if (stopped || typeof text !== "string" || text.length > MAX_BODY) return false;
        if (/^\s*#EXTM3U(?:\r?\n|$)/.test(text)) {
            candidate(url, "hls", mime, "", evidence);
            const lines = text.split(/\r?\n/, MAX_NODES);
            let variant = false;
            for (const raw of lines) {
                const line = raw.trim();
                if (/^#EXT-X-STREAM-INF:/.test(line)) { variant = true; continue; }
                if (/^#EXT-X-(?:MEDIA|I-FRAME-STREAM-INF):/.test(line)) {
                    const match = /(?:^|,)URI="([^"\r\n]{1,8192})"/.exec(line.slice(line.indexOf(":") + 1));
                    if (match) candidate(resolveAgainst(match[1], url), kindFromURL(match[1]) || "hls", "", "", evidence);
                }
                if (!line || line[0] === "#") continue;
                if (variant) candidate(resolveAgainst(line, url), "hls", "", "", evidence);
                variant = false;
                // EXTINF segments, keys and initialization fragments are not complete media.
            }
            return true;
        }
        if (isDASH(text)) {
            candidate(url, "dash", mime, "", evidence);
            // Only alternate manifest locations are actionable. SegmentTemplate,
            // Initialization and representation BaseURL values may be fragments.
            let offset = 0;
            let locations = 0;
            // Move forward over complete tags. Malformed XML must not make a
            // backtracking regular expression rescan the entire response.
            for (let nodes = 0; nodes < MAX_NODES && locations < 64; nodes++) {
                const start = text.indexOf("<", offset);
                if (start === -1) break;
                const end = text.indexOf(">", start + 1);
                if (end === -1) break;
                offset = end + 1;
                if (!/^(?:[A-Za-z_][\w.-]*:)?Location(?:\s|$)/.test(text.slice(start + 1, Math.min(end, start + 129)))) continue;
                const close = text.indexOf("<", offset);
                if (close === -1 || close - offset > MAX_URL) continue;
                if (!/^<\/(?:[A-Za-z_][\w.-]*:)?Location\s*>/.test(text.slice(close, close + 128))) continue;
                const value = text.slice(offset, close).trim().replace(/&(?:amp|quot|apos|lt|gt);/g, entity => ({
                    "&amp;": "&", "&quot;": "\"", "&apos;": "'", "&lt;": "<", "&gt;": ">"
                }[entity]));
                candidate(resolveAgainst(value, url), "dash", "", "", evidence);
                locations++;
            }
            return true;
        }
        return false;
    }

    function resolveAgainst(value, base) {
        if (typeof value !== "string" || value.length > MAX_URL) return "";
        try { return new URL(value, base || document.baseURI).href; } catch (_) { return ""; }
    }

    function inspectText(text, url, mime, evidence) {
        if (stopped || typeof text !== "string" || text.length > MAX_BODY) return;
        if (inspectManifest(text, url, mime, evidence)) return;
        if (/^\s*[\[{]/.test(text)) inspectJSON(text, evidence);
    }

    function scriptText(node) {
        let text = "";
        let child = node.firstChild;
        let count = 0;
        while (child && count++ < 16) {
            if (child.nodeType === 3 || child.nodeType === 4) {
                if (child.length > MAX_BODY - text.length) { warn("metadata_limit"); return ""; }
                text += child.data;
            }
            child = child.nextSibling;
        }
        if (child) { warn("metadata_limit"); return ""; }
        return text;
    }

    function textSignature(text) {
        let hash = 2166136261;
        for (let i = 0; i < text.length; i++) hash = Math.imul(hash ^ text.charCodeAt(i), 16777619);
        return text.length + ":" + (hash >>> 0);
    }

    function inspectElement(node) {
        if (stopped || !node || node.nodeType !== 1) return;
        try {
            const tag = node.localName;
            const title = pageTitle(node);
            const attr = name => node.getAttribute(name) || "";
            if (tag === "video" || tag === "audio") {
                candidate(attr("src"), tag, attr("type"), title, "DOM");
                candidate(node.currentSrc, tag, attr("type"), title, "DOM");
                if (tag === "video") candidate(attr("poster"), "image", "", title, "DOM");
                if (node.mediaKeys) encryptedWarning();
            } else if (tag === "source") {
                const parentTag = node.parentElement && node.parentElement.localName;
                const kind = parentTag === "picture" ? "image" : parentTag === "audio" ? "audio" : "video";
                candidate(attr("src"), kind, attr("type"), title, "DOM");
                if (parentTag === "picture") srcset(attr("srcset"), title);
            } else if (tag === "track") {
                candidate(attr("src"), "subtitle", attr("type"), title, "DOM");
            } else if (tag === "img") {
                for (const name of ["src", "data-src", "data-original"]) candidate(attr(name), "image", "", title, "DOM");
                candidate(node.currentSrc, "image", "", title, "DOM");
                srcset(attr("srcset"), title);
                srcset(attr("data-srcset"), title);
            } else if (tag === "a") {
                knownCandidate(attr("href"), "DOM", "");
            } else if (tag === "meta") {
                const property = (attr("property") || attr("name")).toLowerCase();
                if (/^(?:og|twitter):image(?::url|:secure_url)?$/.test(property)) candidate(attr("content"), "image", "", title, "DOM");
                if (/^og:video(?::url|:secure_url)?$/.test(property) || property === "twitter:player:stream") candidate(attr("content"), "video", "", title, "DOM");
                if (/^og:audio(?::url|:secure_url)?$/.test(property)) candidate(attr("content"), "audio", "", title, "DOM");
            } else if (tag === "script") {
                const type = attr("type").toLowerCase().split(";", 1)[0].trim();
                if (type === "application/ld+json" || type === "application/json" || /^(?:__NEXT_DATA__|__NUXT_DATA__)$/.test(node.id || "")) {
                    const text = scriptText(node);
                    const signature = textSignature(text);
                    if (scriptSignatures.get(node) !== signature) {
                        scriptSignatures.set(node, signature);
                        inspectJSON(text, "DOM");
                    }
                }
            }
        } catch (_) { /* host objects and page-defined properties are untrusted */ }
    }

    function queueDOM(root, shallow) {
        if (stopped || !root || queuedRoots.has(root) || domJobs.length >= 64) return;
        if (root.nodeType !== 1 && root.nodeType !== 9) return;
        queuedRoots.add(root);
        domJobs.push({ root, stack: null, count: 0, shallow: !!shallow });
        if (domTimer === null) domTimer = later(drainDOM, 25);
    }

    function drainDOM() {
        domTimer = null;
        let remaining = 64;
        while (!stopped && domJobs.length && remaining > 0) {
            const job = domJobs[0];
            if (!job.stack) {
                const root = job.root.nodeType === 9 ? job.root.documentElement : job.root;
                job.stack = root ? [{ node: root, depth: 0 }] : [];
            }
            while (job.stack.length && job.count < MAX_NODES && remaining-- > 0) {
                const item = job.stack.pop();
                job.count++;
                inspectElement(item.node);
                if (!job.shallow && item.depth < MAX_DEPTH) {
                    let child = item.node.lastElementChild;
                    let count = 0;
                    while (child && count++ < MAX_NODES && job.stack.length < MAX_NODES) {
                        job.stack.push({ node: child, depth: item.depth + 1 });
                        child = child.previousElementSibling;
                    }
                }
            }
            if (!job.stack.length || job.count >= MAX_NODES) {
                if (job.stack.length) warn("metadata_limit");
                queuedRoots.delete(job.root);
                domJobs.shift();
            }
        }
        if (!stopped && domJobs.length) domTimer = later(drainDOM, 25);
    }

    function textMIME(mime) {
        return /(?:json|mpegurl|dash\+xml)/.test(mime) || /^(?:text\/(?:plain|xml)|application\/xml)$/.test(mime);
    }

    async function inspectResponse(response) {
        let reader = null;
        try {
            if (stopped || !response || response.type === "opaque" || response.type === "opaqueredirect") return;
            const url = typeof response.url === "string" ? response.url : "";
            const mime = mimeValue(response.headers.get("content-type"));
            knownCandidate(url, "fetch", mime);
            if (stopped || !textMIME(mime) || !response.body) return;
            if (bodyReads >= 128 || readers.size >= 4) { warn("body_limit"); return; }
            const length = response.headers.get("content-length");
            if (length && /^\d+$/.test(length) && Number(length) > MAX_BODY) { warn("body_limit"); return; }
            const clone = response.clone();
            if (!clone.body || typeof clone.body.getReader !== "function") return;
            reader = clone.body.getReader();
            readers.add(reader);
            bodyReads++;
            const chunks = [];
            let bytes = 0;
            let iterations = 0;
            while (!stopped && bytes < MAX_BODY && iterations++ < MAX_NODES) {
                const part = await reader.read();
                if (stopped || part.done) break;
                if (!part.value || typeof part.value.byteLength !== "number") break;
                const available = Math.min(part.value.byteLength, MAX_BODY - bytes);
                // Copy only the bounded prefix; a stream chunk may itself be huge.
                chunks.push(new Uint8Array(part.value.buffer, part.value.byteOffset, available).slice());
                bytes += available;
                if (part.value.byteLength > available) break;
            }
            if (stopped) return;
            if (bytes >= MAX_BODY || iterations > MAX_NODES) warn("body_limit");
            const body = new Uint8Array(bytes);
            let offset = 0;
            for (const chunk of chunks) { body.set(chunk, offset); offset += chunk.length; }
            inspectText(new TextDecoder("utf-8").decode(body), url, mime, "fetch");
        } catch (_) { /* clone, streaming and decoding support vary by engine */ }
        finally {
            if (reader) {
                readers.delete(reader);
                try { const result = reader.cancel(); if (result) nativeThen.call(result, undefined, () => {}); } catch (_) { /* already closed */ }
                try { reader.releaseLock(); } catch (_) { /* pending read */ }
            }
        }
    }

    function wrapMethod(owner, name, apply) {
        try {
            const descriptor = Object.getOwnPropertyDescriptor(owner, name);
            if (!descriptor || typeof descriptor.value !== "function" || typeof Proxy !== "function") return;
            const original = descriptor.value;
            const wrapped = new Proxy(original, { apply: (target, thisArg, args) => apply(target, thisArg, args) });
            Object.defineProperty(owner, name, Object.assign({}, descriptor, { value: wrapped }));
            restorers.push(() => {
                if (owner[name] === wrapped) Object.defineProperty(owner, name, descriptor);
            });
        } catch (_) { /* a page can make an API non-configurable */ }
    }

    function requestURL(input) {
        if (typeof input === "string") return input;
        // Native getters brand-check without invoking a page-defined toString.
        try {
            if (typeof Request === "function") return Object.getOwnPropertyDescriptor(Request.prototype, "url").get.call(input);
        } catch (_) { /* not a Request */ }
        try { return Object.getOwnPropertyDescriptor(URL.prototype, "href").get.call(input); } catch (_) { return ""; }
    }

    function installNetworkObservers() {
        wrapMethod(window, "fetch", (original, self, args) => {
            const result = Reflect.apply(original, self, args);
            if (!stopped) {
                try {
                    knownCandidate(requestURL(args[0]), "request", "");
                    // Return the original promise, including its rejection behavior.
                    nativeThen.call(result, response => {
                        if (!stopped) { try { void inspectResponse(response); } catch (_) { /* observation only */ } }
                    }, () => {});
                } catch (_) { /* observation must not change fetch behavior */ }
            }
            return result;
        });
        if (typeof XMLHttpRequest !== "function") return;
        const proto = XMLHttpRequest.prototype;
        wrapMethod(proto, "open", (original, self, args) => {
            const result = Reflect.apply(original, self, args);
            if (!stopped) {
                try { xhrURLs.set(self, typeof args[1] === "string" ? resolveAgainst(args[1], document.baseURI) : ""); } catch (_) { /* native receiver required */ }
            }
            return result;
        });
        wrapMethod(proto, "send", (original, self, args) => {
            let listener = null;
            if (!stopped) {
                try {
                    const oldListener = xhrListeners.get(self);
                    if (oldListener) self.removeEventListener("loadend", oldListener);
                    knownCandidate(xhrURLs.get(self), "request", "");
                    listener = () => {
                        xhrListeners.delete(self);
                        if (stopped) return;
                        try {
                            if (self.readyState !== 4) return;
                            const mime = mimeValue(self.getResponseHeader("content-type"));
                            const url = typeof self.responseURL === "string" && self.responseURL ? self.responseURL : xhrURLs.get(self);
                            knownCandidate(url, "xhr", mime);
                            if (!textMIME(mime) || (self.responseType !== "" && self.responseType !== "text")) return;
                            if (bodyReads >= 128) { warn("body_limit"); return; }
                            const length = self.getResponseHeader("content-length");
                            if (length && /^\d+$/.test(length) && Number(length) > MAX_BODY) { warn("body_limit"); return; }
                            const text = self.responseText;
                            if (typeof text === "string" && text.length <= MAX_BODY) { bodyReads++; inspectText(text, url, mime, "xhr"); }
                            else if (typeof text === "string") warn("body_limit");
                        } catch (_) { /* responseText can throw for non-text responses */ }
                    };
                    xhrListeners.set(self, listener);
                    self.addEventListener("loadend", listener, { once: true });
                } catch (_) { /* native send remains authoritative */ }
            }
            try { return Reflect.apply(original, self, args); }
            catch (error) {
                if (listener) { try { self.removeEventListener("loadend", listener); xhrListeners.delete(self); } catch (_) { /* invalid receiver */ } }
                throw error;
            }
        });
    }

    function performanceEntries(entries) {
        if (stopped) return;
        for (let i = 0; i < Math.min(entries.length, 256); i++) {
            try {
                const entry = entries[i];
                const kind = entry.initiatorType === "img" ? "image" : /^(?:video|audio)$/.test(entry.initiatorType) ? entry.initiatorType : "";
                if (kind) candidate(entry.name, kind, "", "", "performance");
                else knownCandidate(entry.name, "performance", "");
            } catch (_) { /* unsupported resource timing entry */ }
        }
    }

    function scanHTML() {
        // Bounded raw-source scan: catches media URLs embedded (and escaped) in inline scripts
        // that the structured DOM walk never sees. At most MAX_HTML_SCANS passes, 3s apart.
        if (stopped || htmlScans >= MAX_HTML_SCANS) return;
        htmlScans++;
        let html = "";
        try { html = document.documentElement ? document.documentElement.outerHTML : ""; } catch (_) { return; }
        if (!html || html.length > MAX_HTML_BYTES) return;
        MEDIA_SCAN_RX.lastIndex = 0;
        let match, count = 0;
        while ((match = MEDIA_SCAN_RX.exec(html)) !== null && count < 64) {
            count++;
            const url = match[0].replace(/\\\//g, "/").replace(/\\u0026/gi, "&").replace(/&amp;/g, "&");
            candidate(url, "", "", "", "html-scan");
        }
        if (htmlScans < MAX_HTML_SCANS) htmlTimer = later(scanHTML, 3000);
    }

    function autoplayLargest() {
        // Nudge lazy players: mute and play the largest paused viewport video so it issues its
        // media requests. Main frame only; a refused play() is swallowed (page-controlled).
        if (stopped || autoplayDone) return;
        autoplayDone = true;
        try {
            if (window.top !== window) return;
            let best = null, bestArea = 40000;
            const videos = document.querySelectorAll("video");
            for (let i = 0; i < videos.length && i < 64; i++) {
                const video = videos[i];
                if (!video.paused) continue;
                const rect = video.getBoundingClientRect();
                const area = Math.max(0, rect.width) * Math.max(0, rect.height);
                if (area > bestArea) { bestArea = area; best = video; }
            }
            if (best) {
                best.muted = true;
                const promise = best.play();
                if (promise && promise.catch) promise.catch(() => {});
                // Lazy players keep the <video> src-less until a play control is clicked; nudge the
                // visible play button/overlay so the player issues its manifest (m3u8/mpd) requests.
                if (!best.currentSrc) {
                    const sel = ".vjs-big-play-button,button[class*='play' i],[class*='play-button' i],"
                        + "[class*='playbtn' i],[class*='play-overlay' i] button,button[aria-label*='play' i],"
                        + "[data-action='play'],[class*='poster' i] button";
                    const btns = document.querySelectorAll(sel);
                    for (let i = 0; i < btns.length && i < 8; i++) {
                        const r = btns[i].getBoundingClientRect();
                        if (r.width > 8 && r.height > 8) { try { btns[i].click(); } catch (_) {} break; }
                    }
                }
            }
        } catch (_) { /* page-controlled */ }
        later(refresh, 300);
    }

    function encryptedWarning() {
        warn("protected");
    }

    function stop() {
        if (stopped) return;
        stopped = true;
        if (flushTimer !== null) clearTimeout(flushTimer);
        if (domTimer !== null) clearTimeout(domTimer);
        if (htmlTimer !== null) clearTimeout(htmlTimer);
        flushTimer = domTimer = htmlTimer = null;
        if (mutationObserver) mutationObserver.disconnect();
        if (performanceObserver) performanceObserver.disconnect();
        document.removeEventListener("DOMContentLoaded", refresh);
        document.removeEventListener("encrypted", encryptedWarning, true);
        document.removeEventListener("waitingforkey", encryptedWarning, true);
        for (const reader of readers) {
            try { const result = reader.cancel(); if (result) nativeThen.call(result, undefined, () => {}); } catch (_) { /* already closed */ }
        }
        readers.clear();
        for (const restore of restorers) { try { restore(); } catch (_) { /* page changed an API */ } }
        pendingEvents.length = pendingWarnings.length = domJobs.length = 0;
        queuedRoots.clear();
    }

    function refresh() {
        if (stopped) return false;
        queueDOM(document);
        return true;
    }

    try {
        Object.defineProperty(window, "__cozoneMediaObserverRefresh", { configurable: true, value: refresh });
        Object.defineProperty(window, "__cozoneMediaObserverStop", { configurable: true, value: stop });
        installNetworkObservers();
        wrapMethod(URL, "createObjectURL", (original, self, args) => {
            const result = Reflect.apply(original, self, args);
            if (!stopped) {
                try {
                    if (typeof MediaSource === "function" && args[0] instanceof MediaSource) {
                        warn("mse");
                    }
                } catch (_) { /* cross-realm/unsupported MediaSource */ }
            }
            return result;
        });
        document.addEventListener("DOMContentLoaded", refresh);
        document.addEventListener("encrypted", encryptedWarning, true);
        document.addEventListener("waitingforkey", encryptedWarning, true);
        if (typeof MutationObserver === "function") {
            mutationObserver = new MutationObserver(records => {
                if (stopped) return;
                for (let i = 0; i < Math.min(records.length, 128); i++) {
                    const record = records[i];
                    if (record.type === "attributes") queueDOM(record.target, true);
                    else if (record.type === "characterData") queueDOM(record.target.parentElement, true);
                    else {
                        if (record.target && record.target.localName === "script") queueDOM(record.target, true);
                        for (let j = 0; j < Math.min(record.addedNodes.length, 64); j++) queueDOM(record.addedNodes[j]);
                    }
                }
            });
            mutationObserver.observe(document, {
                subtree: true, childList: true, characterData: true, attributes: true,
                attributeFilter: ["src", "srcset", "href", "poster", "content", "type", "property", "name", "data-src", "data-srcset", "data-original"]
            });
        }
        if (typeof PerformanceObserver === "function") {
            try {
                performanceObserver = new PerformanceObserver(list => { if (!stopped) performanceEntries(list.getEntries()); });
                try { performanceObserver.observe({ type: "resource", buffered: true }); }
                catch (_) { performanceObserver.observe({ entryTypes: ["resource"] }); }
            } catch (_) { performanceObserver = null; }
        }
        try { if (window.performance) performanceEntries(performance.getEntriesByType("resource")); } catch (_) { /* resource timing unavailable */ }
        refresh();
        htmlTimer = later(scanHTML, 1500);
        if (document.readyState === "complete") later(autoplayLargest, 1500);
        else window.addEventListener("load", () => later(autoplayLargest, 1500), { once: true });
    } catch (_) {
        // The observer is optional. Partial installations can still be stopped.
        warn("metadata_limit");
    }
})();
