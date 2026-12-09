-- generative_processor.lua
-- Generative trigger: pressing `` ` `` (the backtick) hands the current
-- composition to the resident rerank helper via the IPC files in /tmp.
-- The helper calls the gateway route (gen:im-model) and writes the cleaned
-- model text back. We then store it on the engine context as the
-- "llm_generated" property and refresh the composition so
-- generative_translator yields it as a candidate.
--
-- This file talks to the helper through FILES, never io.popen, so we
-- amortise the ~150-400 ms Python cold-start cost across all keystrokes.

local request_path = "/tmp/rime_context_rerank.in"
local response_path = "/tmp/rime_context_rerank.out"
local lua_log_path = "/tmp/rime_context_rerank.lua.log"
local max_context_chars = 96
local trigger_key = "grave"  -- the backtick (`) key in Rime key repr

-- How long to busy-wait for the response before giving up.
-- CRITICAL: while we wait, the IME main thread is frozen. macOS has an
-- input-method watchdog: if the IME does not respond within its threshold, the
-- OS passes the keystroke straight through to the app, inserting a literal
-- backtick. The measured threshold lies above 2 s and at or below 5 s, so the
-- wait stays at 2 s. Gateway round trips that exceed the wait are dropped
-- (no generated candidate for that press); a stray backtick in the host text
-- is worse than a missed suggestion.
--
-- What the wait actually guarantees (stock Lua has no sub-second wall clock):
--   * response_timeout is measured with os.clock(), i.e. the CPU time of the
--     whole process (all threads). The loop below is a pure CPU spin, so this
--     roughly follows wall time while this thread runs and other threads are
--     idle; it runs ahead of wall time when other threads burn CPU, and falls
--     behind whenever the process is descheduled (os.execute("sleep 1")
--     advances os.clock() by ~0.0002 s).
--   * So poll_response also stops once os.time() (whole seconds) has advanced
--     by ceil(response_timeout) + 1 = 3. Because os.time() ticks once per
--     second, that backstop fires after more than 2 s and at most 3 s of real
--     time.
-- Net: the freeze ends after 2 s of process CPU time or at most 3 s of wall
-- time, whichever comes first.
-- The request also carries response_timeout_ms. The helper uses it as the
-- urllib socket timeout of its proxy call (per socket operation, counted from
-- when the helper picks the request up), instead of a fixed 10 s.
local response_timeout = 2.0
-- Polling step, in CPU seconds of busy-spin between reads. The helper writes
-- the response atomically via rename, so a mid-write read can never happen; we
-- just need to spin until we see the request_id we wrote.
local poll_step = 0.01

local common = require("context_common")
local escape_json = common.escape_json
local context_property = common.context_property
local utf8_tail = common.utf8_tail
local latest_commit_only = common.latest_commit_only

local function lua_log(msg)
  local file = io.open(lua_log_path, 'a')
  if not file then return end
  file:write(os.date('%H:%M:%S '))
  file:write(msg)
  file:write('\n')
  file:close()
end

local request_seq = 0

local function next_request_id()
  request_seq = request_seq + 1
  return string.format("gen-%d-%d", os.time(), request_seq)
end

local function write_gen_request(request_id, input, context_before, context_after)
  local json = string.format(
    '{"request_id":"%s","query_id":"gen","input":"%s","context_before":"%s","context_after":"%s","preedit_variants":["%s"],"candidates":[],"response_timeout_ms":%d}',
    escape_json(request_id),
    escape_json(input),
    escape_json(context_before),
    escape_json(context_after),
    escape_json(input),
    -- integer milliseconds: %d does not depend on the locale's decimal point
    math.floor(response_timeout * 1000 + 0.5)
  )
  local tmp_path = request_path .. ".tmp"
  local file = io.open(tmp_path, 'w')
  if not file then return false end
  file:write(json)
  file:close()
  -- atomic publish: rename is the only way to guarantee the helper does
  -- not observe a half-written request.
  return os.rename(tmp_path, request_path)
end

local function utf8_encode(code)
  if code < 0x80 then
    return string.char(code)
  elseif code < 0x800 then
    return string.char(0xC0 + math.floor(code / 0x40), 0x80 + code % 0x40)
  elseif code < 0x10000 then
    return string.char(0xE0 + math.floor(code / 0x1000),
                       0x80 + math.floor(code / 0x40) % 0x40,
                       0x80 + code % 0x40)
  end
  return string.char(0xF0 + math.floor(code / 0x40000),
                     0x80 + math.floor(code / 0x1000) % 0x40,
                     0x80 + math.floor(code / 0x40) % 0x40,
                     0x80 + code % 0x40)
end

local json_simple_escapes = {
  ['"'] = '"', ['\\'] = '\\', ['/'] = '/',
  b = '\b', f = '\f', n = '\n', r = '\r', t = '\t',
}

local function extract_field(payload, key)
  -- Decode the string value of "key":"..." in the helper's response.
  -- The helper writes compact JSON (separators=(",", ":")), so the key is
  -- followed directly by :" . Every literal quote inside a JSON string is
  -- escaped, so this marker cannot match inside another field's value.
  -- The value is decoded per JSON string rules: \" \\ \/ \b \f \n \r \t and
  -- \uXXXX (surrogate pairs combined, lone surrogates become U+FFFD), emitted
  -- as UTF-8. Returns nil if the key is absent or the string is malformed or
  -- unterminated.
  local _, marker_end = payload:find('"' .. key .. '":"', 1, true)
  if not marker_end then return nil end
  local out = {}
  local i = marker_end + 1
  while true do
    local stop = payload:find('["\\]', i)
    if not stop then return nil end
    if stop > i then out[#out + 1] = payload:sub(i, stop - 1) end
    if payload:sub(stop, stop) == '"' then
      return table.concat(out)
    end
    local esc = payload:sub(stop + 1, stop + 1)
    if esc == 'u' then
      local hex = payload:match('^%x%x%x%x', stop + 2)
      if not hex then return nil end
      local code = tonumber(hex, 16)
      i = stop + 6
      if code >= 0xD800 and code <= 0xDBFF then
        local low_hex = payload:match('^\\u(%x%x%x%x)', i)
        local low = low_hex and tonumber(low_hex, 16)
        if low and low >= 0xDC00 and low <= 0xDFFF then
          code = 0x10000 + (code - 0xD800) * 0x400 + (low - 0xDC00)
          i = i + 6
        else
          code = 0xFFFD
        end
      elseif code >= 0xDC00 and code <= 0xDFFF then
        code = 0xFFFD
      end
      out[#out + 1] = utf8_encode(code)
    else
      local mapped = json_simple_escapes[esc]
      if not mapped then return nil end
      out[#out + 1] = mapped
      i = stop + 2
    end
  end
end

local function poll_response(request_id, timeout_seconds)
  -- Two deadlines, see the response_timeout comment at the top:
  --   * CPU budget: timeout_seconds of os.clock() (fine-grained process CPU
  --     time, not wall time);
  --   * wall backstop: os.time() reaching wall_deadline, which happens after
  --     more than ceil(timeout_seconds) and at most ceil(timeout_seconds) + 1
  --     seconds of real time.
  local cpu_start = os.clock()
  local wall_deadline = os.time() + math.ceil(timeout_seconds) + 1
  while true do
    local file = io.open(response_path, 'r')
    if file then
      local payload = file:read("*a")
      file:close()
      if payload and payload ~= "" then
        local seen = extract_field(payload, "request_id")
        if seen == request_id then
          return extract_field(payload, "generated") or ""
        end
      end
    end
    if (os.clock() - cpu_start) >= timeout_seconds or os.time() >= wall_deadline then
      return nil
    end
    -- Stock Lua has no sleep (socket.select is not always available in the
    -- bundled rime lua, and io.popen on `/bin/sleep` would defeat the
    -- purpose), so busy-spin for poll_step seconds of CPU time. The spin also
    -- checks the wall backstop, because a descheduled process can take far
    -- longer than poll_step of real time to accumulate poll_step of CPU time.
    local target = os.clock() + poll_step
    while os.clock() < target and os.time() < wall_deadline do end
  end
end

local function processor(key, env)
  local context = env.engine.context

  -- If composition is empty, we don't handle the key
  if not context:is_composing() then return 2 end -- kNoop

  local k = key:repr()

  if k == trigger_key then
    -- Consume first: once the trigger key arrives during composition, every
    -- path below returns 1 (kAccepted), never 2, so the backtick cannot fall
    -- through to the speller whether the gateway call succeeds, fails, or
    -- times out. The interaction runs under pcall so a Lua error still
    -- consumes the key.
    lua_log("TRIGGER PRESSED")
    local full_input = context.input
    if full_input == "" then
      -- Composing but empty input: nothing to send, but still eat the key.
      return 1
    end

    local call_ok, call_err = pcall(function()
      local context_before = context_property(context, "surrounding_text_before")
      if context_before == "" then
        context_before = latest_commit_only(context, max_context_chars)
      else
        context_before = utf8_tail(context_before, max_context_chars)
      end
      local context_after = context_property(context, "surrounding_text_after")

      local request_id = next_request_id()
      -- We do NOT remove the response file: the helper rename is atomic,
      -- and we filter responses by request_id so we never confuse a stale
      -- file with our own.
      local ok = write_gen_request(request_id, full_input, context_before, context_after)
      if not ok then
        lua_log("REQUEST WRITE FAILED")
        return
      end

      local generated = poll_response(request_id, response_timeout)
      if generated and generated ~= "" then
        lua_log("LLM RETURNED: " .. generated)
        context:set_property("llm_generated", generated)
        context:refresh_non_confirmed_composition()
      else
        lua_log("LLM TIMED OUT OR EMPTY")
      end
    end)
    if not call_ok then
      lua_log("TRIGGER ERROR: " .. tostring(call_err))
    end

    return 1 -- kAccepted (always eat the trigger key)
  end

  -- Clear property if user types something else
  if key:repr():match("^[a-z]$") then
    context:set_property("llm_generated", "")
  end

  return 2 -- kNoop
end

return processor
