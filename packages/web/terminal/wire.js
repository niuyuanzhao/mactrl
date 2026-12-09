// Terminal WebSocket framing. The workspace terminal protocol is terminado's JSON array framing:
//   client -> server: ["stdin", data] | ["set_size", rows, cols] | ["paste", text] | ["selection_release"]
//   server -> client: ["setup", {...}] | ["stdout", data] | ["disconnect", 1, exitCode?] | ["panel", action, ts]
//                     | ["paste_local"] | ["selection_error", message]
// The decoder also accepts unframed text chunks and {"type":"disconnect"} so older servers keep working.

export function encodeStdin(data) {
  return JSON.stringify(['stdin', String(data ?? '')]);
}

export function encodeResize(rows, cols) {
  if (!Number.isSafeInteger(rows) || !Number.isSafeInteger(cols) || rows < 1 || cols < 1) {
    throw new RangeError('Terminal size must be positive integers.');
  }
  return JSON.stringify(['set_size', rows, cols]);
}

export function encodePaste(text) {
  return JSON.stringify(['paste', String(text ?? '')]);
}

export function encodeSelectionRelease() {
  return JSON.stringify(['selection_release']);
}

/**
 * Classify one server frame.
 * Returns {kind:'setup'} | {kind:'stdout',data} | {kind:'disconnect',exitCode} | {kind:'panel',action,ts}
 * | {kind:'paste_local'} | {kind:'selection_error',message}.
 */
export function decodeServerFrame(raw) {
  if (typeof raw !== 'string') return { kind: 'stdout', data: raw };
  const first = raw.charCodeAt(0);
  // Only frames that start with '[' or '{' can be protocol envelopes.
  if (first !== 0x5b && first !== 0x7b) return { kind: 'stdout', data: raw };
  let packet;
  try {
    packet = JSON.parse(raw);
  } catch {
    return { kind: 'stdout', data: raw };
  }
  if (Array.isArray(packet) && typeof packet[0] === 'string') {
    switch (packet[0]) {
      case 'setup':
        return { kind: 'setup' };
      case 'stdout':
        return { kind: 'stdout', data: typeof packet[1] === 'string' ? packet[1] : '' };
      case 'disconnect':
        // terminado sends ["disconnect", 1] (optionally with the PTY exit code) only when the PTY died.
        if (packet[1] !== 1) return { kind: 'stdout', data: raw };
        return { kind: 'disconnect', exitCode: Number.isSafeInteger(packet[2]) ? packet[2] : null };
      case 'panel':
        return { kind: 'panel', action: typeof packet[1] === 'string' ? packet[1] : '', ts: packet[2] ?? null };
      case 'paste_local':
        return { kind: 'paste_local' };
      case 'selection_error':
        return { kind: 'selection_error', message: typeof packet[1] === 'string' ? packet[1] : '' };
      default:
        return { kind: 'stdout', data: raw };
    }
  }
  if (packet && typeof packet === 'object' && !Array.isArray(packet)
      && packet.type === 'disconnect' && Object.keys(packet).length === 1) {
    return { kind: 'disconnect', exitCode: null };
  }
  return { kind: 'stdout', data: raw };
}
