-- generative_translator.lua
-- Yields a single LLM-generated candidate if the generative_processor
-- has stored one in context property "llm_generated".

local function translator(input, seg, env)
  if not seg:has_tag("abc") then return end

  local context = env.engine.context
  local generated = context:get_property("llm_generated")

  if generated and generated ~= "" then
    local cand = Candidate("gen", seg.start, seg._end, generated, " 🪄")
    cand.quality = 999
    yield(cand)
  end
end

return translator
