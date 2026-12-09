-- select_extended.lua
-- Lets the user pick the 11th to 20th visible candidate with
-- Control+1 .. Control+0 (i.e. positions 10..19 *within the current page*),
-- because Rime's native select_keys only addresses positions 0..9.
--
-- This relies on page_size being >= 20 in default.custom.yaml so that
-- positions 10..19 actually exist on a page; if you change page_size
-- below 20 these bindings simply do nothing for unreachable positions.

-- Map from Rime key repr to the 0-based offset *inside the current page*.
-- Control+1 -> offset 10 (the visual "11."), .. Control+9 -> offset 18,
-- Control+0 -> offset 19 (the visual "20.").
local key_to_offset = {
  ["Control+1"] = 10,
  ["Control+2"] = 11,
  ["Control+3"] = 12,
  ["Control+4"] = 13,
  ["Control+5"] = 14,
  ["Control+6"] = 15,
  ["Control+7"] = 16,
  ["Control+8"] = 17,
  ["Control+9"] = 18,
  ["Control+0"] = 19,
}

local function processor(key, env)
  local ctx = env.engine.context
  if not ctx:is_composing() then
    return 2 -- kNoop
  end

  local offset = key_to_offset[key:repr()]
  if offset == nil then
    return 2
  end

  local segment = ctx.composition:back()
  if not segment then return 2 end
  local menu = segment.menu
  if not menu then return 2 end

  local page_size = env.engine.schema.config:get_int("menu/page_size") or 10
  if offset >= page_size then
    return 2  -- position not reachable at this page_size
  end

  -- selected_index is an ABSOLUTE index into the whole candidate list and
  -- tracks the current page (0, 20, 40, ... for page_size=20), so the page
  -- start is derived from it. `offset` is page-RELATIVE, hence the sum;
  -- comparing the two directly would ignore Control past the first page.
  local selected = segment.selected_index or 0
  local page_start = selected - (selected % page_size)
  local target = page_start + offset

  -- Make sure that absolute position actually exists. prepare(N) materialises
  -- the first N candidates and returns how many are available; if the menu is
  -- shorter (last page is partial), give up rather than wrap around.
  if menu:prepare(target + 1) <= target then
    return 2
  end

  if ctx:select(target) then
    return 1 -- kAccepted
  end
  return 2
end

return processor
