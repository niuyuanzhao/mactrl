# Resident worker: one JSON request per input line, one JSON response per output line.
# The protocol keeps private copies of fds 0 and 1; whatever a job or a C solver prints goes to a log.
# Solver C libraries often write to stdout. Do not defer their logs until optimize! returns.
@static if Sys.isapple()
    const SOLVER_STDOUT = unsafe_load(cglobal(:__stdoutp, Ptr{Cvoid}))
    const SOLVER_STDERR = unsafe_load(cglobal(:__stderrp, Ptr{Cvoid}))
    const NO_BUFFERING = 2 # macOS _IONBF
elseif Sys.islinux()
    const SOLVER_STDOUT = unsafe_load(cglobal(:stdout, Ptr{Cvoid}))
    const SOLVER_STDERR = unsafe_load(cglobal(:stderr, Ptr{Cvoid}))
    const NO_BUFFERING = 2 # glibc _IONBF
end
if @isdefined(NO_BUFFERING)
    for stream in (SOLVER_STDOUT, SOLVER_STDERR)
        ccall(:setvbuf, Cint, (Ptr{Cvoid}, Ptr{Cvoid}, Cint, Csize_t), stream, C_NULL, NO_BUFFERING, 0)
    end
end

import JSON
using JuMP, HiGHS

const REQUESTS = fdio(ccall(:dup, Cint, (Cint,), 0), true)
const REPLIES = fdio(ccall(:dup, Cint, (Cint,), 1), true)
const LOG_LIMIT = 262144
const VALUE_LIMIT = 10_000

plain(x::AbstractDict) = Dict{String,Any}(string(k) => plain(v) for (k, v) in x)
plain(x::AbstractVector) = isempty(x) ? Float64[] : identity.([plain(v) for v in x])
plain(x) = x

# JSON form of a result, for comparing it with an expected value; `nothing` when it has none.
struct NoValue end
json_value(x::Union{Bool,AbstractString}) = x
json_value(x::Integer) = typemin(Int64) <= x <= typemax(Int64) ? Int64(x) : string(x)
json_value(x::Real) = (y = Float64(x); isfinite(y) ? y : throw(NoValue()))
json_value(x::Symbol) = string(x)
json_value(x::Union{AbstractVector,Tuple}) =
    length(x) <= VALUE_LIMIT ? Any[json_value(v) for v in x] : throw(NoValue())
json_value(x::AbstractMatrix) =
    length(x) <= VALUE_LIMIT ? Any[json_value(collect(row)) for row in eachrow(x)] : throw(NoValue())
json_value(x::Union{AbstractDict,NamedTuple}) =
    length(x) <= VALUE_LIMIT ? Dict{String,Any}(string(k) => json_value(v) for (k, v) in pairs(x)) : throw(NoValue())
json_value(_) = throw(NoValue())

finite(x) = x isa Real && isfinite(x) ? Float64(x) : nothing

function attempt(f)
    try
        return f()
    catch
        return nothing
    end
end

function optimization_summary(name, model)
    status = attempt(() -> termination_status(model))
    (status === nothing || status == MOI.OPTIMIZE_NOT_CALLED) && return nothing
    return Dict{String,Any}(
        "model" => name,
        "solver" => attempt(() -> solver_name(model)),
        "termination_status" => string(status),
        "primal_status" => attempt(() -> string(primal_status(model))),
        "dual_status" => attempt(() -> string(dual_status(model))),
        "objective_sense" => attempt(() -> string(objective_sense(model))),
        "objective_value" => finite(attempt(() -> objective_value(model))),
        "objective_bound" => finite(attempt(() -> objective_bound(model))),
        "relative_gap" => finite(attempt(() -> relative_gap(model))),
        "solve_time_s" => finite(attempt(() -> solve_time(model))),
        "num_variables" => attempt(() -> num_variables(model)),
    )
end

function solved_models(space, value)
    found, seen = Any[], Base.IdSet{Any}()
    function visit(name, item)
        if item isa JuMP.AbstractModel && !(item in seen)
            push!(seen, item)
            row = optimization_summary(name, item)
            row === nothing || push!(found, row)
        end
    end
    for name in names(space; all = true)
        startswith(string(name), '#') && continue
        isdefined(space, name) && visit(string(name), getglobal(space, name))
    end
    visit("result", value)
    return found
end

function evaluate(request)
    space = Module(gensym(:compute))
    # NLopt also exports `optimize!`; the explicit import keeps JuMP's when a job loads NLopt.
    Core.eval(space, :(using JuMP, HiGHS, LinearAlgebra; using JuMP: optimize!))
    Core.eval(space, Expr(:(=), :inputs, plain(something(get(request, "inputs", nothing), Dict{String,Any}()))))
    last = include_string(space, request["code"], "<compute>")
    return Base.invokelatest(report, space, last)  # globals the job defined are visible only in the new world
end

function report(space, last)
    value = isdefined(space, :result) ? getglobal(space, :result) : last
    details = Dict{String,Any}()
    models = solved_models(space, value)
    isempty(models) || (details["optimization"] = models)
    if value !== nothing && !(value isa JuMP.AbstractModel)
        try
            details["value"] = json_value(value)
        catch err
            err isa NoValue || rethrow()
        end
    end
    text = value === nothing || value isa JuMP.AbstractModel ? "" :
           value isa AbstractString ? String(value) : sprint(show, value; context = :limit => true)
    return Dict{String,Any}("ok" => true, "result" => first(text, 20_000), "details" => details)
end

function failure(err)
    while err isa LoadError
        err = err.error
    end
    return first(sprint(showerror, err), 4000)
end

for line in eachline(REQUESTS)
    started = time()
    request = try
        JSON.parse(line)
    catch
        Dict{String,Any}()
    end
    host_log = get(request, "log_path", nothing)
    log, handle = host_log === nothing ? mktemp() : (host_log, open(host_log, "w"))
    reply = try
        redirect_stdio(; stdin = devnull, stdout = handle, stderr = handle) do
            try
                Base.invokelatest(evaluate, request)
            catch err
                Dict{String,Any}("ok" => false, "error" => failure(err))
            finally
                Libc.flush_cstdio()
            end
        end
    finally
        close(handle)
    end
    reply["stdout"] = open(io -> String(read(io, LOG_LIMIT)), log)
    filesize(log) > LOG_LIMIT && (get!(reply, "details", Dict{String,Any}())["stdout_truncated"] = true)
    host_log === nothing && rm(log; force = true)
    reply["stdout"] = isvalid(reply["stdout"]) ? reply["stdout"] : filter(isvalid, reply["stdout"])
    reply["engine_version"] = string(VERSION)
    reply["elapsed_ms"] = round(Int, 1000 * (time() - started))
    println(REPLIES, JSON.json(reply))
    flush(REPLIES)
end
