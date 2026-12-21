// Stats "rating distribution" chart: one bar per whole star, 1-10. A half
// point (7.5, #592) counts towards the star it sits on (7), so it doesn't
// add an extra bar after 10.
export function ratingBars(distribution: { rating: number; count: number }[]): { rating: number; count: number }[] {
  const ratingMap = new Map<number, number>();
  for (let r = 1; r <= 10; r++) ratingMap.set(r, 0);
  distribution.forEach(d => {
    const star = Math.min(10, Math.max(1, Math.floor(d.rating)));
    ratingMap.set(star, ratingMap.get(star)! + d.count);
  });
  return Array.from(ratingMap, ([rating, count]) => ({ rating, count }));
}
