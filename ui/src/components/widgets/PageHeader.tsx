import { createContext, useContext } from "react";
import type { ReactNode } from "react";
import { Link } from "react-router-dom";
import { cn } from "@/lib/utils";

// Settings pages sit in a centred column, with the title at its top instead of a bar.
export const SettingsColumnContext = createContext(false);

interface Crumb {
  label: string;
  to: string;
}

export function PageHeader({
  title,
  description,
  breadcrumbs,
  actions,
}: {
  title: ReactNode;
  description?: string;
  breadcrumbs?: Crumb[];
  actions?: ReactNode;
}) {
  const inColumn = useContext(SettingsColumnContext);
  return (
    <header
      className={cn(
        "flex w-full shrink-0 flex-wrap items-center",
        inColumn ? "min-h-9 gap-2" : "min-h-12 border-b bg-card px-3",
      )}
    >
      <div
        className={cn(
          "flex min-w-0 grow flex-col justify-center gap-0.5 overflow-hidden",
          !inColumn && "p-2",
        )}
      >
        {breadcrumbs && (
          <nav
            aria-label="Breadcrumb"
            className="flex min-w-0 items-center gap-1.5 text-xs text-muted-foreground"
          >
            {breadcrumbs.map((crumb, i) => (
              <span
                key={crumb.to}
                className="flex min-w-0 items-center gap-1.5"
              >
                {i > 0 && <span aria-hidden>/</span>}
                <Link
                  className="truncate transition-colors hover:text-foreground"
                  to={crumb.to}
                >
                  {crumb.label}
                </Link>
              </span>
            ))}
          </nav>
        )}
        <h1
          className={cn(
            "truncate font-semibold",
            inColumn ? "text-title" : "text-base",
          )}
        >
          {title}
        </h1>
        {description && (
          <p
            className="line-clamp-2 w-0 min-w-full text-xs text-muted-foreground sm:line-clamp-1"
            title={description}
          >
            {description}
          </p>
        )}
      </div>
      {actions && (
        <div
          className={cn(
            "flex flex-wrap items-center gap-2",
            !inColumn && "p-2",
          )}
        >
          {actions}
        </div>
      )}
    </header>
  );
}
