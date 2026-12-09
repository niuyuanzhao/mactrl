local function filter(translation, env)
  for cand in translation:iter() do
    yield(cand)
  end
end

return filter
