# Solve one small problem with a known answer per solver. Prints `SMOKE {"name": "" | "reason"}`.
# Each solver loads and fails on its own, so one broken package does not hide the others.
import JSON
using JuMP

const RESULTS = Dict{String,String}()

for name in (:HiGHS, :Ipopt, :Clarabel, :SCS, :SCIP, :NLopt, :Juniper, :Pajarito, :Alpine)
    try
        @eval import $name
    catch err
        RESULTS["load $name"] = first(sprint(showerror, err), 400)
    end
end

function check(f, name)
    RESULTS[name] = try
        reason = f()
        reason === nothing ? "" : string(reason)
    catch err
        first(sprint(showerror, err), 400)
    end
end

function expect(model, objective; tol = 1e-4)
    optimize!(model)
    status = termination_status(model)
    status in (MOI.OPTIMAL, MOI.LOCALLY_SOLVED, MOI.ALMOST_OPTIMAL) || return "status $status"
    got = objective_value(model)
    return isapprox(got, objective; atol = tol, rtol = tol) ? nothing : "objective $got, expected $objective"
end

quiet(solver, options...) = optimizer_with_attributes(solver, MOI.Silent() => true, options...)

function knapsack(solver)
    model = Model(solver)
    @variable(model, x[1:3], Bin)
    @constraint(model, 2x[1] + 3x[2] + 4x[3] <= 5)
    @objective(model, Max, 3x[1] + 4x[2] + 6x[3])
    return model
end

function smallest_correlation(solver)  # smallest X[1,2] with X >= 0 and unit diagonal
    model = Model(solver)
    @variable(model, X[1:2, 1:2], PSD)
    @constraint(model, [i = 1:2], X[i, i] == 1)
    @objective(model, Min, X[1, 2])
    return model
end

function bilinear(solver)  # nonconvex: the global minimum is -4, a local one is 0
    model = Model(solver)
    @variable(model, -2 <= x <= 2)
    @variable(model, -2 <= y <= 2)
    @objective(model, Min, x * y)
    return model
end

function integer_quadratic(solver)
    model = Model(solver)
    @variable(model, 0 <= n <= 10, Int)
    @variable(model, 0 <= x <= 10)
    @constraint(model, x + n >= 3.5)
    @objective(model, Min, (x - 0.25)^2 + (n - 3.1)^2)
    return model
end

check("HiGHS MILP") do
    expect(knapsack(quiet(HiGHS.Optimizer)), 7)
end
check("HiGHS QP") do
    model = Model(quiet(HiGHS.Optimizer))
    @variable(model, x[1:2] >= 0)
    @constraint(model, x[1] + x[2] == 1)
    @objective(model, Min, x[1]^2 + x[2]^2)
    expect(model, 0.5)
end
check("Ipopt NLP") do
    model = Model(quiet(Ipopt.Optimizer))
    @variable(model, x, start = -1.2)
    @variable(model, y, start = 1.0)
    @objective(model, Min, (1 - x)^2 + 100 * (y - x^2)^2 + sin(0 * x))
    expect(model, 0)
end
check("Clarabel SDP") do
    expect(smallest_correlation(quiet(Clarabel.Optimizer)), -1)
end
check("SCS SDP") do
    expect(smallest_correlation(quiet(SCS.Optimizer)), -1; tol = 1e-2)
end
check("SCIP global MINLP") do
    model = bilinear(quiet(SCIP.Optimizer))
    @variable(model, 0 <= n <= 3, Int)
    @constraint(model, exp(model[:x]) <= 1 + 4n)
    expect(model, -4)
end
check("NLopt") do
    model = Model(optimizer_with_attributes(NLopt.Optimizer, "algorithm" => :LD_SLSQP))
    @variable(model, x >= 0, start = 1)
    @objective(model, Min, (x - 2)^2)
    expect(model, 0)
end
check("Juniper MINLP") do
    nl = quiet(Ipopt.Optimizer)
    expect(integer_quadratic(optimizer_with_attributes(Juniper.Optimizer, "nl_solver" => nl, "log_levels" => String[])),
           0.0725; tol = 1e-3)
end
check("Pajarito MICP") do
    model = Model(optimizer_with_attributes(Pajarito.Optimizer, "verbose" => false,
                                            "oa_solver" => quiet(HiGHS.Optimizer),
                                            "conic_solver" => quiet(Clarabel.Optimizer)))
    @variable(model, n, Int)
    @variable(model, t)
    @constraint(model, [t, n - 1.4, 1.0] in SecondOrderCone())
    @objective(model, Min, t)
    expect(model, sqrt(1.16); tol = 1e-3)
end
check("Alpine global polynomial") do
    model = bilinear(optimizer_with_attributes(Alpine.Optimizer, "nlp_solver" => quiet(Ipopt.Optimizer),
                                               "mip_solver" => quiet(HiGHS.Optimizer), "log_level" => 0))
    expect(model, -4; tol = 1e-3)
end
check("model files") do
    mktempdir() do dir
        for extension in ("mps", "lp", "nl")
            path = joinpath(dir, "model.$extension")
            source = if extension == "nl"
                integer_quadratic(nothing)
            else
                m = Model()
                @variable(m, x[1:2] >= 0, Int)
                @constraint(m, x[1] + 2x[2] >= 3)
                @objective(m, Min, 2x[1] + 3x[2])
                m
            end
            write_to_file(source, path)
            # The reader defaults to the legacy nonlinear interface, which SCIP rejects.
            back = extension == "nl" ? read_from_file(path; use_nlp_block = false) : read_from_file(path)
            set_optimizer(back, extension == "nl" ? quiet(SCIP.Optimizer) : quiet(HiGHS.Optimizer))
            reason = expect(back, extension == "nl" ? 0.0725 : 5; tol = 1e-3)
            reason === nothing || return "$extension: $reason"
        end
        return nothing
    end
end

println("SMOKE ", JSON.json(RESULTS))
