// Studios (production companies) and networks on the movie and show pages.
// Every company with a name is shown, in the order the API sends them; a
// logo is used when there is one, otherwise the name. Only companies with a
// real id get a link to their /studio/{id} or /network/{id} page.

export type CompanyKind = "studio" | "network";

export interface CompanyInput {
  id?: number | null;
  name?: string | null;
  logo_path?: string | null;
}

export interface CompanyLink {
  name: string;
  logo: string | null;
  href: string | null;
}

export function companyLinks(
  entries: readonly (CompanyInput | null | undefined)[] | null | undefined,
  kind: CompanyKind,
): CompanyLink[] {
  return (entries ?? []).flatMap((entry) => {
    const name = entry?.name?.trim();
    if (!name) return [];
    const id = entry?.id;
    const href = typeof id === "number" && Number.isInteger(id) && id > 0 ? `/${kind}/${id}` : null;
    return [{ name, logo: entry?.logo_path || null, href }];
  });
}
