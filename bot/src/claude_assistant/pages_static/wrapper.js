/* Claub's page wrapper (pages.py): frames the agent's page in a sandboxed iframe and relays between
   it and Claub. The page socket gives this viewer its view token (hello); the page's files are under
   /app/pages/v/<token>/. The page reaches this window only over the MessageChannel port sent to
   the iframe's window after it says it is ready, so no other window can talk to it. What goes up the
   socket is coalesced here (the page cannot be trusted to): the newest state and action list at most
   every 250 ms, activity at most once a second, and results only for actions Claub asked for.
   After a reconnect the wrapper names the token its iframe was loaded with (rebind), so the page's
   later fetches keep working. After a reload (a republish), a page that declares a "restore" action
   is given the last state it reported, to get back to where it was. */
(function () {
  "use strict";
  var id = location.pathname.split("/")[3];
  var frame = document.getElementById("page");
  var dot = document.getElementById("dot");
  var BACKOFF_MS = [1000, 2000, 5000, 10000];
  var COALESCE_MS = 250;
  var MAX_STATE = 64 * 1024;
  var socket = null;
  var attempt = 0;
  var token = null; // the newest token Claub gave this viewer
  var frameToken = null; // the token the iframe was loaded with
  var restoreWith = null; // the state to hand the reloaded page's "restore" action
  var loads = 0; // iframe loads so far
  var portLoad = -1; // the load the current port was made for
  var port = null;
  var lastState = null; // the newest state frame, resent after a reconnect
  var lastActions = null;
  var outgoing = {}; // coalesced frames by type
  var flushTimer = null;
  var lastActiveAt = 0;
  var asked = new Set(); // call_ids of actions sent to the page and not yet answered

  function send(frame) {
    if (socket && socket.readyState === WebSocket.OPEN) socket.send(JSON.stringify(frame));
  }

  function flush() {
    flushTimer = null;
    ["state", "actions"].forEach(function (type) {
      if (outgoing[type]) send(outgoing[type]);
      delete outgoing[type];
    });
  }

  function coalesce(frame) {
    outgoing[frame.type] = frame;
    if (flushTimer === null) flushTimer = setTimeout(flush, COALESCE_MS);
  }

  function active(visible) {
    var now = Date.now();
    if (visible && now - lastActiveAt < 1000) return;
    if (visible) lastActiveAt = now;
    send({ type: "active", visible: visible });
  }

  function fromPage(event) {
    var m = event.data;
    if (!m || typeof m !== "object") return;
    if (m.type === "state") {
      var text = m.too_large ? "" : JSON.stringify(m.state === undefined ? null : m.state);
      if (m.too_large || new Blob([text]).size > MAX_STATE) {
        console.warn("Claub: the page's state is over 64 KB, so it was dropped");
        lastState = { type: "state", too_large: true };
      } else {
        lastState = { type: "state", state: JSON.parse(text) };
      }
      coalesce(lastState);
    } else if (m.type === "actions" && Array.isArray(m.list)) {
      lastActions = { type: "actions", list: m.list.slice(0, 50) };
      coalesce(lastActions);
      if (restoreWith !== null && event.target === port && portLoad === loads) {
        var state = restoreWith;
        restoreWith = null;
        var declared = m.list.some(function (a) { return a && a.name === "restore"; });
        // Not in `asked`: its answer is the page's own business, never sent up.
        if (declared) port.postMessage({ type: "action", call_id: "restore", name: "restore", args: state });
      }
    } else if (m.type === "result" && asked.has(m.call_id)) {
      asked.delete(m.call_id);
      flush(); // the state the action left goes up before its answer
      send({ type: "result", call_id: m.call_id, ok: m.ok === true, value: m.value, error: m.error });
    } else if (m.type === "active") {
      active(true);
    }
  }

  function load() {
    var last = lastState && lastState.state;
    restoreWith = frameToken !== null && last && typeof last === "object" && Object.keys(last).length ? last : null;
    frameToken = token;
    loads++;
    frame.src = "/app/pages/v/" + token + "/index.html";
  }

  function connect() {
    var scheme = location.protocol === "https:" ? "wss://" : "ws://";
    socket = new WebSocket(scheme + location.host + "/app/pages/" + id + "/socket");
    socket.onmessage = function (event) {
      var m;
      try {
        m = JSON.parse(event.data);
      } catch (err) {
        return;
      }
      if (m.type === "hello") {
        attempt = 0;
        dot.className = "on";
        dot.title = "Connected to Claub";
        var first = token === null;
        token = m.token; // kept for any later reload; the page stays where it is
        if (first) {
          load();
        } else {
          send({ type: "rebind", token: frameToken });
          if (lastState) send(lastState);
          if (lastActions) send(lastActions);
        }
        if (document.visibilityState === "visible") active(true);
      } else if (m.type === "action") {
        if (!port) {
          send({ type: "result", call_id: m.call_id, ok: false, error: "the page is still loading" });
          return;
        }
        asked.add(m.call_id);
        port.postMessage({ type: "action", call_id: m.call_id, name: m.name, args: m.args });
      } else if (m.type === "reload" && token) {
        load();
      }
    };
    socket.onclose = function () {
      dot.className = "";
      dot.title = "Not connected to Claub";
      asked.clear();
      setTimeout(connect, BACKOFF_MS[Math.min(attempt++, BACKOFF_MS.length - 1)]);
    };
  }

  // The page's ready message: only from the iframe's own window. Each new document gets a new port.
  window.addEventListener("message", function (event) {
    if (event.source !== frame.contentWindow || !event.data || event.data.type !== "claub-ready") return;
    if (port) port.close();
    var channel = new MessageChannel();
    port = channel.port1;
    portLoad = loads;
    port.onmessage = fromPage;
    frame.contentWindow.postMessage({ type: "claub-port" }, "*", [channel.port2]);
  });
  frame.addEventListener("load", function () {
    frame.focus();
    if (frame.contentWindow) frame.contentWindow.focus();
  });
  document.addEventListener("visibilitychange", function () {
    active(document.visibilityState === "visible");
  });
  window.addEventListener("focus", function () {
    active(true);
  });
  connect();
})();
