using Microsoft.EntityFrameworkCore;

namespace Shop.Api.Services;

public class OrderService
{
    private readonly AppDbContext _db;

    public OrderService(AppDbContext db)
    {
        _db = db;
    }

    public Task<List<Order>> RecentPaid(int customerId)
    {
        return _db.Orders
            .AsNoTracking()
            .Where(o => o.CustomerId == customerId && o.Status == "paid")
            .OrderByDescending(o => o.CreatedAt)
            .Take(20)
            .ToListAsync();
    }

    public Task<List<object>> PageTotals()
    {
        return _db.Orders
            .Where(o => o.Total > 100)
            .OrderBy(o => o.Id)
            .Skip(10)
            .Take(25)
            .Select(o => new { o.Id, o.Total })
            .ToListAsync();
    }

    public Task<int> PaidCount()
    {
        return _db.Orders.CountAsync(o => o.Status == "paid");
    }

    public Task<bool> HasLargeOrder()
    {
        return _db.Orders.AnyAsync(o => o.Total >= 500 && o.Status != "cancelled");
    }

    public Task<List<Order>> Search(string term)
    {
        return _db.Orders
            .Where(o => o.Name.StartsWith("A") && o.Status == "open")
            .Include(o => o.Customer)
            .ToListAsync();
    }

    public List<Order> RawPaid()
    {
        return _db.Orders
            .FromSqlRaw("SELECT id, status FROM orders WHERE status = 'paid'")
            .ToList();
    }

    public Task<List<Order>> Interpolated(string status)
    {
        return _db.Orders
            .FromSqlInterpolated($"SELECT * FROM orders WHERE status = {status}")
            .ToListAsync();
    }
}
