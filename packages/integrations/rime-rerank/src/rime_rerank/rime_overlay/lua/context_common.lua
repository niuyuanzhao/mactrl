-- context_common.lua
-- Helpers shared by generative_processor.lua and context_rerank_filter.lua.

local function escape_json(s)
  s = s or ""
  s = s:gsub('\\', '\\\\'):gsub('"', '\\"'):gsub('\n', '\\n'):gsub('\r', '\\r')
  s = s:gsub('[%z\1-\31]', function(c) return string.format('\\u%04x', string.byte(c)) end)
  return s
end

local function context_property(context, name)
  if not context then return "" end
  local ok, value = pcall(function() return context:get_property(name) end)
  if not ok or not value then return "" end
  return value
end

local function utf8_char_count(text)
  local _, count = text:gsub("[\1-\127\194-\244][\128-\191]*", "")
  return count
end

local function utf8_tail(text, max_chars)
  local total = utf8_char_count(text)
  if total <= max_chars then return text end
  local skip = total - max_chars
  local index = 1
  local seen = 0
  for start_index in text:gmatch("()[\1-\127\194-\244][\128-\191]*") do
    if seen == skip then
      index = start_index
      break
    end
    seen = seen + 1
  end
  return text:sub(index)
end

local function latest_commit_only(context, max_chars)
  if not context or not context.commit_history then return "" end
  local latest_ok, latest = pcall(function() return context.commit_history:latest_text() end)
  if not latest_ok or not latest or latest == "" then
    local ok, records = pcall(function() return context.commit_history:to_table() end)
    if not ok or not records then return "" end
    for i = #records, 1, -1 do
      local text = records[i] and records[i].text or ""
      if text ~= "" then
        latest = text
        break
      end
    end
  end
  if not latest or latest == "" then return "" end
  return utf8_tail(latest, max_chars)
end

return {
  escape_json = escape_json,
  context_property = context_property,
  utf8_char_count = utf8_char_count,
  utf8_tail = utf8_tail,
  latest_commit_only = latest_commit_only,
}
