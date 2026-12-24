using Microsoft.EntityFrameworkCore;

namespace Shop.Api.Services;

public class UnsupportedService
{
    private readonly AppDbContext _db;

    public List<Order> LowerCase()
    {
        return _db.Orders.Where(o => o.Name.ToLower() == "x").ToList();
    }

    public List<Order> NavigationFilter()
    {
        return _db.Orders.Where(o => o.Customer.Country == "US").ToList();
    }

    public List<Order> OpaquePredicate(Func<Order, bool> predicate)
    {
        return _db.Orders.Where(predicate).ToList();
    }

    public List<Order> Grouped()
    {
        return _db.Orders.GroupBy(o => o.CustomerId).Select(g => g.First()).ToList();
    }

    public List<Order> InterpolatedPredicate(string status)
    {
        return _db.Orders.Where(o => o.Status == $"{status}").ToList();
    }
}
