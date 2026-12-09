-- =====================================================================
-- TUNING (edit these constants and redeploy; the filter does not read
-- environment variables, Squirrel.app would not inherit them anyway).
--
-- final_score(candidate) =
--     -rime_position * rime_step
--   + mlm_lambda * (mlm_logp - softmax_baseline)
--   + (candidate text appears in surrounding context ? context_bonus : 0)
--   + length_bonus * (consumed_input_bytes / total_input_bytes)
--   + (consumed_input_bytes >= total_input_bytes ? full_match_bonus : 0)
-- =====================================================================
local rime_step        = 0.3   -- weight of rime's own ordering prior
local mlm_lambda       = 1.5   -- how aggressively the model can rerank
local context_bonus    = 1.0   -- bonus when candidate already appears around the caret
-- Length pressure is now intrinsic to the MLM score (sum of per-token logp,
-- no length normalization), so these external bonuses are disabled by default.
-- Set them to small positive numbers if you want to *additionally* nudge
-- long candidates beyond what the model already does.
local length_bonus     = 0.0
local full_match_bonus = 0.0
local top_n            = 80    -- only rerank the first N rime candidates
local max_context_chars = 96   -- truncate surrounding context to this many CJK chars
-- IPC and log paths. Change here if you also change them on the helper side.
local request_path  = "/tmp/rime_context_rerank.in"
local response_path = "/tmp/rime_context_rerank.out"
local debug_path    = "/tmp/rime_context_rerank.lua.log"

local common = require("context_common")
local escape_json = common.escape_json
local context_property = common.context_property
local utf8_char_count = common.utf8_char_count
local utf8_tail = common.utf8_tail
local latest_commit_only = common.latest_commit_only

local function lua_log(msg)
  local file = io.open(debug_path, 'a')
  if not file then return end
  file:write(os.date('%H:%M:%S '))
  file:write(msg)
  file:write('\n')
  file:close()
end

local function encode_string_list(values)
  local parts = {}
  for i, text in ipairs(values) do
    parts[i] = '"' .. escape_json(text) .. '"'
  end
  return '[' .. table.concat(parts, ',') .. ']'
end

local function first_codepoint(text)
  if not text or text == "" then return nil end
  local b1 = string.byte(text, 1)
  if not b1 then return nil end
  if b1 < 0x80 then return b1 end
  if b1 < 0xC2 then return nil end
  if b1 < 0xE0 then
    local b2 = string.byte(text, 2) or 0
    return ((b1 - 0xC0) << 6) | (b2 - 0x80)
  end
  if b1 < 0xF0 then
    local b2 = string.byte(text, 2) or 0
    local b3 = string.byte(text, 3) or 0
    return ((b1 - 0xE0) << 12) | ((b2 - 0x80) << 6) | (b3 - 0x80)
  end
  local b2 = string.byte(text, 2) or 0
  local b3 = string.byte(text, 3) or 0
  local b4 = string.byte(text, 4) or 0
  return ((b1 - 0xF0) << 18) | ((b2 - 0x80) << 12) | ((b3 - 0x80) << 6) | (b4 - 0x80)
end

local function is_emoji_like(text)
  if not text or text == "" then return false end
  -- ZWJ-glued emoji sequences.
  if text:find("\226\128\141", 1, true) then return true end
  -- Variation Selector-16 (U+FE0F) forces emoji presentation on plain chars.
  if text:find("\239\184\143", 1, true) then return true end
  -- Combining Enclosing Keycap (U+20E3).
  if text:find("\226\131\163", 1, true) then return true end
  local cp = first_codepoint(text)
  if not cp then return false end
  if cp >= 0x1F000 and cp <= 0x1FFFF then return true end
  if cp >= 0x2600 and cp <= 0x27BF then return true end
  return false
end

local function is_noise_candidate(text)
  if not text or text == "" then return true end
  if is_emoji_like(text) then return true end
  if utf8_char_count(text) == 1 and #text == 1 then
    -- single ASCII char like rime-ice A-Z bridging entries
    return true
  end
  return false
end

local function utf8_head(text, max_chars)
  if utf8_char_count(text) <= max_chars then return text end
  local last_byte = #text
  local seen = 0
  for start_index in text:gmatch("()[\1-\127\194-\244][\128-\191]*") do
    if seen == max_chars then
      last_byte = start_index - 1
      break
    end
    seen = seen + 1
  end
  return text:sub(1, last_byte)
end

local function fnv1a(text)
  local hash = 2166136261
  for i = 1, #text do
    hash = (hash ~ string.byte(text, i)) & 0xffffffff
    hash = (hash * 16777619) & 0xffffffff
  end
  return string.format('%08x', hash)
end

local function request_id(input, context_before, context_after, candidates)
  return fnv1a(input .. "\31" .. context_before .. "\31" .. context_after .. "\31" .. table.concat(candidates, "\31"))
end

local function lua_query_id(input, context_before, context_after)
  -- FNV-1a over input, before and after joined by U+001F; the helper computes
  -- the same digest (rime_protocol.compute_query_id) for its responses.
  return fnv1a(input .. "\31" .. context_before .. "\31" .. context_after)
end

local function encode_request(id, query_id, input, context_before, context_after, preedit_variants, candidates)
  return string.format(
    '{"request_id":"%s","query_id":"%s","input":"%s","context_before":"%s","context_after":"%s","preedit_variants":%s,"candidates":%s}',
    escape_json(id),
    escape_json(query_id),
    escape_json(input),
    escape_json(context_before),
    escape_json(context_after),
    encode_string_list(preedit_variants),
    encode_string_list(candidates)
  )
end

local function unescape_json_string(text)
  text = text:gsub('\\n', '\n'):gsub('\\r', '\r'):gsub('\\"', '"'):gsub('\\\\', '\\')
  text = text:gsub('\\u(%x%x%x%x)', function(hex)
    local n = tonumber(hex, 16)
    if not n then return '' end
    if n < 0x80 then
      return string.char(n)
    elseif n < 0x800 then
      return string.char(0xC0 + (n >> 6), 0x80 + (n & 0x3F))
    else
      return string.char(
        0xE0 + (n >> 12),
        0x80 + ((n >> 6) & 0x3F),
        0x80 + (n & 0x3F)
      )
    end
  end)
  return text
end

local function decode_string_array(block)
  if not block then return nil end
  local out = {}
  for item in block:gmatch('"((\\.[^"]*)*[^"]*)"') do
    out[#out + 1] = unescape_json_string(item)
  end
  if #out == 0 then
    for item in block:gmatch('"([^"]*)"') do
      out[#out + 1] = unescape_json_string(item)
    end
  end
  return out
end

local function decode_number_array(block)
  if not block then return nil end
  local out = {}
  for num in block:gmatch('[%-%d%.eE]+') do
    out[#out + 1] = tonumber(num)
  end
  return out
end

local function decode_response(text)
  local query_id = text:match('"query_id"%s*:%s*"([^"]*)"')
  local input = text:match('"input"%s*:%s*"([^"]*)"')
  local candidates_block = text:match('"candidates"%s*:%s*%[(.-)%]')
  local scores_block = text:match('"scores"%s*:%s*%[([^%]]*)%]')
  local generated = text:match('"generated"%s*:%s*"([^"]*)"')
  local candidates = decode_string_array(candidates_block)
  local scores = decode_number_array(scores_block)
  if not query_id or not candidates or not scores or #candidates ~= #scores then
    return nil
  end
  return { query_id = query_id, input = input, candidates = candidates, scores = scores, generated = generated }
end

local function read_response(expected_query_id, expected_input)
  local file = io.open(response_path, 'r')
  if not file then return nil end
  local text = file:read('*all')
  file:close()
  local response = decode_response(text)
  if not response then return nil end
  -- Because the helper is asynchronous and Lua runs synchronously
  -- on each keystroke, an exact (query_id == expected_query_id) match would
  -- always lag by at least one keystroke. We relax this: accept any response
  -- whose input is a prefix of (or equal to) the current input. Score lookup
  -- is by candidate TEXT, so stale candidates simply don't match and the
  -- anchor logic handles the rest.
  if not response.input or response.input == "" then return nil end
  if expected_input:sub(1, #response.input) ~= response.input then return nil end
  return response
end

local function build_score_lookup(response)
  local lookup = {}
  for i, text in ipairs(response.candidates) do
    -- Keep the first occurrence; helper already deduped before scoring.
    if not lookup[text] then
      lookup[text] = response.scores[i]
    end
  end
  return lookup
end

local function write_request(id, query_id, input, context_before, context_after, preedit_variants, candidates)
  local file = io.open(request_path, 'w')
  if not file then return end
  file:write(encode_request(id, query_id, input, context_before, context_after, preedit_variants, candidates))
  file:close()
end

local function dedup_strings(values)
  local seen = {}
  local out = {}
  for _, value in ipairs(values) do
    if value and value ~= "" and not seen[value] then
      seen[value] = true
      out[#out + 1] = value
    end
  end
  return out
end

local function collect_preedit_variants(context, input, candidates)
  local variants = { input }
  if context then
    local ok_preedit, preedit = pcall(function() return context:get_preedit() end)
    if ok_preedit and preedit then
      if type(preedit) == "table" then
        for _, key in ipairs({ "text", "preedit" }) do
          if preedit[key] and preedit[key] ~= "" then
            variants[#variants + 1] = preedit[key]
          end
        end
      elseif type(preedit) == "string" and preedit ~= "" then
        variants[#variants + 1] = preedit
      end
    end
    local ok_commit, commit_preview = pcall(function() return context:get_commit_text() end)
    if ok_commit and type(commit_preview) == "string" and commit_preview ~= "" then
      variants[#variants + 1] = commit_preview
    end
    local ok_script, script_text = pcall(function() return context:get_script_text() end)
    if ok_script and type(script_text) == "string" and script_text ~= "" then
      variants[#variants + 1] = script_text
    end
  end
  if candidates[1] and candidates[1].text and candidates[1].text ~= "" then
    variants[#variants + 1] = candidates[1].text
  end
  return dedup_strings(variants)
end

local function filter(translation, env)
  local candidates = {}
  for cand in translation:iter() do
    candidates[#candidates + 1] = cand
  end

  if #candidates <= 1 then
    for _, cand in ipairs(candidates) do yield(cand) end
    return
  end

  local context = env.engine.context
  local input = context and context.input or ""
  local context_before = context_property(context, "surrounding_text_before")
  if context_before == "" then
    context_before = latest_commit_only(context, max_context_chars)
  else
    context_before = utf8_tail(context_before, max_context_chars)
  end
  local context_after = utf8_head(context_property(context, "surrounding_text_after"), max_context_chars)
  local limit = math.min(#candidates, top_n)

  -- Build dedup map over the first `limit` candidates.
  local dedup_texts = {}
  local dedup_index_by_text = {}
  local rep_dedup_index = {}      -- original position (1..limit) -> dedup position (1..#dedup_texts)
  for i = 1, limit do
    local text = candidates[i].text
    if not is_noise_candidate(text) then
      local existing = dedup_index_by_text[text]
      if existing then
        rep_dedup_index[i] = existing
      else
        dedup_texts[#dedup_texts + 1] = text
        dedup_index_by_text[text] = #dedup_texts
        rep_dedup_index[i] = #dedup_texts
      end
    end
  end

  if #dedup_texts <= 1 then
    for _, cand in ipairs(candidates) do yield(cand) end
    return
  end

  local preedit_variants = collect_preedit_variants(context, input, candidates)
  do
    local preedit_text = ""
    local ok_preedit, preedit = pcall(function() return context:get_preedit() end)
    if ok_preedit and preedit then
      if type(preedit) == "table" and preedit.text then preedit_text = preedit.text end
      if type(preedit) == "string" then preedit_text = preedit end
    end
    local script_text = ""
    local ok_script, script = pcall(function() return context:get_script_text() end)
    if ok_script and type(script) == "string" then script_text = script end
    lua_log(string.format("probe input=%q preedit=%q script=%q variants=%s",
      input, preedit_text, script_text, table.concat(preedit_variants, "|")))
  end
  local query_id = lua_query_id(input, context_before, context_after)
  local id = request_id(input, context_before, context_after, dedup_texts)

  local response = read_response(query_id, input)
  lua_log(string.format("filter input=%q qid=%s response=%s top_lua=%s",
    input, query_id, response and "HIT" or "MISS",
    candidates[1] and candidates[1].text or ""))
  if response then
    local score_lookup = build_score_lookup(response)
    local matched_scores = {}
    for _, score in pairs(score_lookup) do
      matched_scores[#matched_scores + 1] = score
    end
    local matched = #matched_scores > 0

    -- Compute a softmax baseline so MLM scores become "relative to the field"
    -- rather than absolute logp values. Subtracting log-sum-exp / N is the
    -- log of the uniform-prior posterior baseline -- candidates above this
    -- level get a positive perturbation, below get negative.
    local mlm_baseline = 0
    if matched then
      local max_score = -math.huge
      for _, s in ipairs(matched_scores) do
        if s > max_score then max_score = s end
      end
      local sum_exp = 0
      for _, s in ipairs(matched_scores) do
        sum_exp = sum_exp + math.exp(s - max_score)
      end
      mlm_baseline = max_score + math.log(sum_exp) - math.log(#matched_scores)
    end

    -- Anchor (for unk-only / unscored): keep them near the median, slight
    -- preference for earlier rime positions.
    local median = 0
    if matched then
      table.sort(matched_scores)
      local n = #matched_scores
      if n % 2 == 1 then
        median = matched_scores[(n + 1) // 2]
      else
        median = (matched_scores[n // 2] + matched_scores[n // 2 + 1]) / 2
      end
    end
    local noise_floor = (matched and (matched_scores[1] - 5.0)) or -100.0

    -- Pre-strip context to a CJK-only view for the contains-bonus test, so we
    -- don't reward a candidate just because its bytes happen to appear inside
    -- a pinyin tail like "shi". Keep this cheap: simple character pass.
    local function cjk_only(text)
      if not text or text == "" then return "" end
      local out = {}
      for char in text:gmatch("[\1-\127\194-\244][\128-\191]*") do
        if #char >= 3 then
          out[#out + 1] = char
        end
      end
      return table.concat(out)
    end
    local ctx_concat = cjk_only(context_before) .. cjk_only(context_after)

    local input_len = #input
    local function candidate_consumed_len(cand)
      if not cand then return 0 end
      local s = cand._start or cand.start
      local e = cand._end or cand["end"]
      if type(s) == "number" and type(e) == "number" and e > s then
        return e - s
      end
      return 0
    end

    local sortable = {}

    for i = 1, limit do
      local cand = candidates[i]
      local text = cand.text
      local rime_prior = -(i - 1) * rime_step
      local final

      if is_noise_candidate(text) then
        -- Symbols / single-ASCII bridging: keep them in the list but strictly
        -- below anything the model is willing to score. Preserve their relative
        -- order so rime-ice's symbol path still feels stable.
        final = noise_floor - i * 0.001
      else
        local score = score_lookup[text]
        local perturb
        if score == nil then
          -- Model has no opinion (unk-only). Treat as neutral perturbation,
          -- so the candidate keeps its rime position almost exactly.
          perturb = 0
        else
          perturb = mlm_lambda * (score - mlm_baseline)
        end
        local bonus = 0
        if text ~= "" and ctx_concat:find(text, 1, true) then
          bonus = context_bonus
        end
        -- Length pressure: how many input bytes did this candidate consume?
        -- Single-char continuations consume 2 bytes, longer phrases consume
        -- the whole syllable run. Without this the model happily promotes
        -- locally-fluent 1-char candidates over the intended phrase.
        local consumed = candidate_consumed_len(cand)
        local length_term = 0
        if consumed > 0 and input_len > 0 then
          length_term = length_bonus * (consumed / math.max(1, input_len))
          if consumed >= input_len then
            length_term = length_term + full_match_bonus
          end
        end
        final = rime_prior + perturb + bonus + length_term
      end

      sortable[#sortable + 1] = { index = i, score = final }
    end
    if matched then
      table.sort(sortable, function(a, b)
        if a.score == b.score then return a.index < b.index end
        return a.score > b.score
      end)
      local top_after = ""
      for i = 1, math.min(5, #sortable) do
        top_after = top_after .. candidates[sortable[i].index].text .. ","
      end
      lua_log(string.format("  sorted top5=%s matched=%d baseline=%.2f lambda=%.2f step=%.2f",
        top_after, #matched_scores, mlm_baseline, mlm_lambda, rime_step))
      for _, item in ipairs(sortable) do yield(candidates[item.index]) end
      for i = limit + 1, #candidates do yield(candidates[i]) end
      return
    end
  end

  write_request(id, query_id, input, context_before, context_after, preedit_variants, dedup_texts)
  for _, cand in ipairs(candidates) do yield(cand) end
end

return filter
