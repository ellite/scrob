// Air, release and premiere dates arrive as bare "YYYY-MM-DD" with no time or
// timezone. new Date() reads that as UTC midnight, so formatting it in any zone
// behind UTC would show the previous day (#648). Such a value has to be
// formatted in UTC, whatever zone the caller asked for.
const DATE_ONLY = /^\d{4}-\d{2}-\d{2}$/;

export function dateOptions(
  date: unknown,
  options?: Intl.DateTimeFormatOptions,
): Intl.DateTimeFormatOptions | undefined {
  return typeof date === "string" && DATE_ONLY.test(date) ? { ...options, timeZone: "UTC" } : options;
}
