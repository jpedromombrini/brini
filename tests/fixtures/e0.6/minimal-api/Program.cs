var builder = WebApplication.CreateBuilder(args);
var app = builder.Build();

app.MapPost("/items", (CreateItem request) =>
{
    if (string.IsNullOrWhiteSpace(request.Name) || request.Quantity == 0)
    {
        return Results.BadRequest(new { error = "Name and non-zero quantity are required." });
    }

    // Intentional synthetic defect for the separately authorized pilot:
    // negative quantities are accepted because the baseline checks only zero.
    return Results.Created($"/items/{request.Name}", new { request.Name, request.Quantity });
});

app.Run();

internal sealed record CreateItem(string Name, int Quantity);
