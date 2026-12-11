"use client";

import Link from "next/link";
import { useState, useSyncExternalStore } from "react";
import { AlertTriangle, ChevronRight } from "lucide-react";

import { Loading } from "@/components/loading";
import { PageBadge } from "@/components/page-badge";
import { QueryError } from "@/components/query-error";
import { StatusBadge, title } from "@/components/review-list";
import { ScreenHeader } from "@/components/screen";
import { StatusPill, type StatusTone } from "@/components/status-pill";
import { getAutoDraftStatus } from "@/lib/api/auto-drafts";
import { asUtc, dayHeading, dayKey, timeAgo, timeOfDay } from "@/lib/format";
import { pageAvatarRaw } from "@/lib/page-avatar";
import type { AutoDraftPage, AutoDraftRun, AutoDraftStatus, Draft } from "@/lib/types";
import { useQuery } from "@/lib/use-query";
import { cn } from "@/lib/utils";

/**
 * Is the automation working, and is anything about to run dry.
 *
 * Deliberately **not** scoped to the selected Page. Every other screen answers
 * a question about one Page; this one answers "is anything wrong anywhere",
 * which the switcher cannot ask - an operator running seven automated Pages
 * would have to click through all seven to find the empty one.
 *
 * The shape is the Overview's, not a dashboard's. This began as three boxed
 * tiles over a bordered table and read as a control panel: three equal boxes
 * make nothing important, which is the opposite of what a monitor is for. The
 * summary is one line now - figures carrying the weight, words between them
 * muted - and both tables are the app's own, down to the header
 * and the day headings the Review queue groups by.
 */

const STALE_AFTER_HOURS = 26;
/**
 * How long without a run before the automation is treated as stopped.
 *
 * A little over a day rather than exactly one: a cron tick can land late
 * often enough - ten to thirty minutes is ordinary - that a 24h threshold
 * would cry wolf on a perfectly healthy night.
 */

const BATCH_MINUTES = 10;
/**
 * How far back "the last run" reaches when totalling its drafts.
 *
 * One run writes a row per Page microseconds apart, so an equal-timestamp test
 * matched a single row and reported one Page's drafts as the whole night's.
 * Ten minutes is far longer than a run takes to record and far shorter than a
 * day between runs.
 */

const LOW_WATER = 5;
/** At or below this many unused posts, a Page is worth looking at. */

const DAYS = 7;
/** How far back the log and each Page's strip reach. */

const STUCK_MINUTES = 30;
/**
 * A draft still writing after this long has hung. A restart is already swept to
 * `failed` by `sweep_stranded`, so this only catches a writer that never returns.
 */

/** `4h 12m`. Deliberately not seconds - nothing here is worth a ticking digit. */
function until(target: Date, now: Date): string {
  const minutes = Math.max(0, Math.round((target.getTime() - now.getTime()) / 60_000));
  const hours = Math.floor(minutes / 60);
  return hours > 0 ? `${hours}h ${minutes % 60}m` : `${minutes}m`;
}

type PoolState = { tone: StatusTone; label: string; why: string };

/**
 * What one source's remaining pool means, or null when that source is off.
 *
 * Three states, not a number with a colour: "no competitors" is a Settings
 * problem and "none left this week" is a dry spell, and they are both zero.
 * Telling them apart is the entire reason `assigned_competitors` is on the
 * response. The sentence is a tooltip rather than a line under the name -
 * seven rows of explanation competed with the data they were explaining.
 */
function competitorPool(page: AutoDraftPage): PoolState | null {
  if (page.competitor_count === null) return null;
  if (page.assigned_competitors === 0) {
    return {
      tone: "neutral",
      label: "Not set up",
      why: "No competitors are ticked for this Page. Add some on Settings.",
    };
  }
  return left(page.available, "unused competitor posts from the last 7 days");
}

/** RSS is counted at the last run, not now: re-reading every feed and asking
 *  the model again on each poll is not worth a fresher number. */
function rssPool(page: AutoDraftPage): PoolState | null {
  if (page.rss_count === null) return null;
  if (page.feeds === 0) {
    return { tone: "neutral", label: "Not set up", why: "This Page has no feeds. Add some on Settings." };
  }
  if (page.rss_available === null) {
    return { tone: "neutral", label: "Pending", why: "Counted at the first RSS run." };
  }
  return left(page.rss_available, "more feed items fit, as at the last run");
}

function left(count: number, what: string): PoolState {
  if (count === 0) return { tone: "negative", label: "Nothing left", why: `No ${what}.` };
  if (count <= LOW_WATER) return { tone: "waiting", label: "Running low", why: `${count} ${what}.` };
  return { tone: "positive", label: "Ready", why: `${count} ${what}.` };
}

const WORST: StatusTone[] = ["negative", "waiting", "busy", "neutral", "positive"];

/** The Page's pill: its worst switched-on source. */
function worst(states: (PoolState | null)[]): PoolState | null {
  const on = states.filter((state): state is PoolState => state !== null);
  on.sort((a, b) => WORST.indexOf(a.tone) - WORST.indexOf(b.tone));
  return on[0] ?? null;
}

const isOn = (page: AutoDraftPage) => page.competitor_count !== null || page.rss_count !== null;

function isStuck(draft: Draft, now: Date | null): boolean {
  return (
    draft.status === "generating" &&
    now !== null &&
    now.getTime() - asUtc(draft.created_at).getTime() > STUCK_MINUTES * 60_000
  );
}

/**
 * One run row's outcome, the way a job runner labels a run rather than counting
 * it. `run_rss` writes a failure onto the note instead of raising, and this
 * prefix is the only thing that tells it from a short pool.
 *
 * Failed means the run gave the operator nothing. One lost draft out of three
 * is Partial: the night still filled the queue, and red for it would make most
 * nights red.
 */
function runState(run: AutoDraftRun, drafts: Draft[], now: Date | null): PoolState {
  const lost = drafts.filter((draft) => draft.status === "failed" || isStuck(draft, now)).length;
  if (run.note?.startsWith("Could not choose") || (drafts.length > 0 && lost === drafts.length)) {
    return { tone: "negative", label: "Failed", why: run.note ?? "No draft finished." };
  }
  if (drafts.some((draft) => draft.status === "generating" && !isStuck(draft, now))) {
    return { tone: "busy", label: "Writing", why: "Drafts are still being written." };
  }
  if (lost > 0) {
    return {
      tone: "waiting",
      label: "Partial",
      why: `${lost} of ${drafts.length} drafts did not finish.`,
    };
  }
  if (run.drafts_created === 0) {
    return { tone: "neutral", label: "Empty", why: run.note ?? "Nothing to write about." };
  }
  if (run.note) return { tone: "waiting", label: "Partial", why: run.note };
  return { tone: "positive", label: "OK", why: `${run.drafts_created} drafts.` };
}

/** The last `DAYS` scheduled runs, oldest first. Today's counts once it is due. */
function nights(now: Date): Date[] {
  const last = new Date(now);
  last.setUTCDate(last.getUTCDate() - 1);
  return Array.from({ length: DAYS }, (_, i) => {
    const night = new Date(last);
    night.setUTCDate(night.getUTCDate() - (DAYS - 1 - i));
    return night;
  });
}

export default function AutoDraftsScreen() {
  const { data, error } = useQuery<AutoDraftStatus>(
    () => getAutoDraftStatus(DAYS),
    [],
    {
      cacheKey: "auto-draft-status",
      // Each Page has its own times, and a run takes minutes. Polling faster
      // than this would be watching a kettle.
      intervalMs: 60_000,
    },
  );

  const now = useMinuteClock();
  const [showOff, setShowOff] = useState(false);

  if (error) return <QueryError error={error} />;
  if (!data) return <Loading label="Reading the automation" className="h-72" />;

  const made = (runId: number) => data.drafts.filter((draft) => draft.auto_draft_run_id === runId);

  const latest = data.runs[0] ?? null;
  // From the Pages, not the log: the log is a week, and a week of silence is
  // exactly when this has to show.
  const lastRunAt = data.pages
    .map((page) => page.last_run_at)
    .filter((at): at is string => at !== null)
    .sort()
    .at(-1);
  const stale =
    now !== null &&
    lastRunAt !== undefined &&
    (now.getTime() - asUtc(lastRunAt).getTime()) / 3_600_000 > STALE_AFTER_HOURS;

  const lastBatch = latest
    ? data.runs.filter(
        (run) =>
          asUtc(latest.created_at).getTime() - asUtc(run.created_at).getTime() <
          BATCH_MINUTES * 60_000,
      )
    : [];
  const lastDrafts = lastBatch.reduce((sum, run) => sum + run.drafts_created, 0);
  const failed = lastBatch.filter((run) => runState(run, made(run.id), now).tone === "negative");

  // The soonest configured time across every automated Page. Each Page has its
  // own list now, so this is a minimum rather than a copied cron hour.
  const nextAt = data.pages
    .map((page) => page.next_run_at)
    .filter((at): at is string => at !== null)
    .sort()[0];
  const automated = data.pages.filter(isOn);
  const off = data.pages.filter((page) => !isOn(page));
  const attention = automated.filter((page) => {
    const tone = worst([competitorPool(page), rssPool(page)])?.tone;
    return tone === "negative" || tone === "waiting";
  });
  // Each bar is relative to the healthiest Page for that source, the way the
  // Overview scales engagement against its best row. An absolute scale would
  // need a ceiling nobody could defend.
  const bestCompetitor = Math.max(1, ...data.pages.map((page) => page.available));
  const bestRss = Math.max(1, ...data.pages.map((page) => page.rss_available ?? 0));

  // What the next run should make: each switch, capped by what is left. RSS
  // before its first run has no count yet, so it is taken at its word.
  const expected = automated.reduce(
    (sum, page) =>
      sum +
      Math.min(page.competitor_count ?? 0, page.assigned_competitors ? page.available : 0) +
      Math.min(page.rss_count ?? 0, page.feeds ? (page.rss_available ?? page.rss_count ?? 0) : 0),
    0,
  );
  const strip = now ? nights(now) : [];

  return (
    <div className="flex min-h-0 flex-1 flex-col gap-5 overflow-y-auto pb-10">
      <ScreenHeader
        title="Auto-drafts"
        hint="Writes drafts into Review at each Page's set times. Every Page, not just the selected one."
        // Off: this screen is about all Pages at once, so a Page name in the
        // title row would claim a scope it does not have. Same reasoning as
        // Global.
        switcher={false}
      />

      {/* The Overview's summary line, and for its reasons: the figures carry
          the weight, the words between them stay muted, and it costs one line
          where three boxes cost a band across the screen. */}
      <p className="flex flex-wrap items-center gap-x-2 gap-y-1 px-0.5 text-sm text-muted-foreground">
        {/* A past next run means the timer missed its tick; "0m" read as imminent. */}
        {now && nextAt && new Date(nextAt) <= now ? (
          <Figure value="Overdue" label="next run" />
        ) : (
          <Figure
            value={now && nextAt ? until(new Date(nextAt), now) : "-"}
            label="until the next run"
          />
        )}
        <span aria-hidden>·</span>
        <Figure value={`~${expected}`} label="drafts expected" />
        <span aria-hidden>·</span>
        <Figure value={String(automated.length)} label="Pages automated" />
        {latest ? (
          <>
            <span aria-hidden>·</span>
            <Figure
              value={String(lastDrafts)}
              label={`drafts ${timeAgo(latest.created_at)}`}
            />
          </>
        ) : null}

        {failed.length > 0 ? (
          <span
            title={failed.map((run) => named(data.pages, run.page_id)).join(", ")}
            className="inline-flex items-center gap-1 rounded-full bg-destructive/10 px-2 py-0.5 text-xs font-medium tabular-nums text-destructive"
          >
            <AlertTriangle className="size-3" />
            {failed.length}
            <span className="font-normal">failed last run</span>
          </span>
        ) : null}

        {attention.length > 0 ? (
          <span
            title={attention.map((page) => page.page_name).join(", ")}
            className="inline-flex items-center gap-1 rounded-full bg-gold/15 px-2 py-0.5 text-xs font-medium tabular-nums text-foreground"
          >
            <AlertTriangle className="size-3" />
            {attention.length}
            <span className="font-normal text-muted-foreground">
              {attention.length === 1 ? "Page needs attention" : "Pages need attention"}
            </span>
          </span>
        ) : null}
      </p>

      {stale ? (
        <p
          role="status"
          className="flex items-start gap-2 rounded-lg border border-destructive/30 bg-destructive/5 px-3 py-2 text-sm text-destructive"
        >
          <AlertTriangle className="mt-0.5 size-4 shrink-0" />
          <span>
            Nothing has run since {timeAgo(lastRunAt ?? null)}. The schedule may
            have stopped - check the scheduler cron service on Railway.
          </span>
        </p>
      ) : null}

      <section className="shrink-0 overflow-x-auto rounded-xl border">
        <table className="w-full min-w-[52rem]">
          <thead>
            <tr className="border-b bg-muted/30 text-left text-xs text-muted-foreground">
              <th className="px-5 py-3 font-medium">Page</th>
              <th className="w-44 px-5 py-3 font-medium">Facebook left</th>
              <th className="w-44 px-5 py-3 font-medium">RSS left</th>
              <th className="w-44 px-5 py-3 font-medium">Last run</th>
              <th className="w-40 px-5 py-3 font-medium">Last {DAYS} nights</th>
              <th className="w-40 px-5 py-3 font-medium">Status</th>
            </tr>
          </thead>
          <tbody>
            {/* Automated first; the Off Pages fold away, since a row of "Off"
                in every column says one thing six times. */}
            {[...automated, ...(showOff ? off : [])].map((page) => {
              const competitor = competitorPool(page);
              const rss = rssPool(page);
              const state = worst([competitor, rss]);
              const runs = data.runs.filter((run) => run.page_id === page.page_id);
              return (
                <tr
                  key={page.page_id}
                  className={cn(
                    "border-b transition-colors last:border-0 hover:bg-muted/30",
                    !isOn(page) && "opacity-60",
                  )}
                >
                  <td className="px-5 py-3">
                    <PageBadge
                      name={page.page_name}
                      avatarPath={pageAvatarRaw(page)}
                      className="text-[13px]"
                    />
                  </td>

                  <Left count={page.available} best={bestCompetitor} state={competitor} />
                  <Left count={page.rss_available} best={bestRss} state={rss} />

                  <td className="whitespace-nowrap px-5 py-3 text-[13px] text-muted-foreground">
                    {page.last_run_at ? (
                      <>
                        <span className="tabular-nums">{page.last_run_drafts}</span>{" "}
                        {page.last_run_drafts === 1 ? "draft" : "drafts"},{" "}
                        {timeAgo(page.last_run_at)}
                      </>
                    ) : (
                      <span className="text-muted-foreground/70">Never run</span>
                    )}
                  </td>

                  <td className="px-5 py-3">
                    {isOn(page) || runs.length > 0 ? (
                      <Nights nights={strip} runs={runs} made={made} now={now} />
                    ) : null}
                  </td>

                  <td className="px-5 py-3">
                    {state === null ? (
                      <span className="text-[13px] text-muted-foreground/60" title="Switch auto-drafts on in Settings.">
                        Off
                      </span>
                    ) : (
                      <span title={state.why}>
                        <StatusPill tone={state.tone} label={state.label} />
                      </span>
                    )}
                  </td>
                </tr>
              );
            })}
            {off.length > 0 ? (
              <tr>
                <td colSpan={6} className="px-5 py-2">
                  <button
                    type="button"
                    onClick={() => setShowOff((open) => !open)}
                    aria-expanded={showOff}
                    className="flex items-center gap-1.5 text-xs text-muted-foreground hover:text-foreground"
                  >
                    <ChevronRight
                      className={cn("size-3 transition-transform", showOff && "rotate-90")}
                    />
                    {showOff ? "Hide" : "Show"} {off.length}{" "}
                    {off.length === 1 ? "Page" : "Pages"} with auto-drafts off
                  </button>
                </td>
              </tr>
            ) : null}
          </tbody>
        </table>
      </section>

      <RunLog runs={data.runs} pages={data.pages} made={made} now={now} />
    </div>
  );
}

/**
 * The log, grouped by day.
 *
 * Grouped rather than listed because ungrouped it repeated the table above it -
 * the same Page names and the same counts, twice on one screen. A day heading
 * turns it into what it actually is: a history, where the useful reading is
 * "every night this week ran" rather than any single row.
 */
function named(pages: AutoDraftPage[], id: number): string {
  return pages.find((page) => page.page_id === id)?.page_name ?? `Page ${id}`;
}

function RunLog({
  runs,
  pages,
  made,
  now,
}: {
  runs: AutoDraftRun[];
  pages: AutoDraftPage[];
  made: (runId: number) => Draft[];
  now: Date | null;
}) {
  if (runs.length === 0) {
    return (
      <p className="shrink-0 px-0.5 text-sm text-muted-foreground">
        No runs in the last {DAYS} days.
      </p>
    );
  }

  const days: { heading: string; rows: AutoDraftRun[] }[] = [];
  for (const run of runs) {
    const heading = dayHeading(run.created_at);
    const current = days.at(-1);
    if (current && current.heading === heading) current.rows.push(run);
    else days.push({ heading, rows: [run] });
  }

  return (
    <section className="shrink-0 space-y-2">
      <h2 className="px-0.5 text-sm font-medium text-muted-foreground">Run history</h2>
      {/* A grid list, not a table. A table sizes its columns to their content,
          so one long draft title widened the whole log past its border and the
          Time column was clipped off. `minmax(0, 1fr)` lets a title truncate. */}
      <div className="overflow-hidden rounded-xl border">
        <div
          aria-hidden
          className={cn(
            RUN_GRID,
            "hidden border-b bg-muted/30 py-3 text-xs font-medium text-muted-foreground sm:grid",
          )}
        >
          <span>Page</span>
          <span>Drafts</span>
          <span className="text-right">Time</span>
        </div>
        {days.map((day) => (
          <Day
            key={day.heading}
            heading={day.heading}
            rows={day.rows}
            name={(id) => named(pages, id)}
            made={made}
            now={now}
          />
        ))}
      </div>
    </section>
  );
}

/**
 * Page | Drafts | Time from `sm` up. Below it the row stacks: Page and Time on
 * one line, the drafts under them at full width, where a title has room.
 */
const RUN_GRID =
  "grid grid-cols-[minmax(0,1fr)_auto] gap-x-4 gap-y-1.5 px-5 sm:grid-cols-[11rem_minmax(0,1fr)_4rem]";

function Day({
  heading,
  rows,
  name,
  made,
  now,
}: {
  heading: string;
  rows: AutoDraftRun[];
  name: (id: number) => string;
  made: (runId: number) => Draft[];
  now: Date | null;
}) {
  const total = rows.reduce((sum, run) => sum + run.drafts_created, 0);

  return (
    <div className="border-b last:border-0">
      {/* The Review queue's day heading, verbatim in style: the count beside it
          is what makes the group worth having. */}
      <h3 className="border-b bg-muted/20 px-5 py-1.5 text-xs font-medium text-muted-foreground">
        {heading}{" "}
        <span className="text-muted-foreground/60">
          {total} {total === 1 ? "draft" : "drafts"}
        </span>
      </h3>

      <ul className="divide-y">
        {rows.map((run) => {
          const drafts = made(run.id);
          const state = runState(run, drafts, now);
          return (
            <li
              key={run.id}
              className={cn(RUN_GRID, "py-2.5 text-[13px] transition-colors hover:bg-muted/30")}
            >
              <span className="min-w-0">
                <span className="block truncate font-medium">{name(run.page_id)}</span>
                <span className="flex items-center gap-2 pt-0.5 text-xs text-muted-foreground">
                  {run.source === "rss" ? "RSS" : "Facebook posts"}
                  <span title={state.why}>
                    <StatusPill tone={state.tone} label={state.label} />
                  </span>
                </span>
              </span>

              <span className="text-right tabular-nums text-muted-foreground sm:order-last">
                {timeOfDay(run.created_at)}
              </span>

              <div className="col-span-2 min-w-0 sm:col-span-1">
                {/* Drafts made before runs were linked to them have no rows
                    here, so the count is the fallback. */}
                {drafts.length > 0 ? (
                  <ul className="space-y-1.5">
                    {drafts.map((draft) => {
                      const error = isStuck(draft, now)
                        ? `Still writing after ${STUCK_MINUTES} minutes - it has probably hung.`
                        : draft.status === "failed"
                          ? draft.error
                          : null;
                      return (
                        <li key={draft.id} className="min-w-0">
                          <div className="flex min-w-0 items-center gap-3">
                            <Link
                              href={`/review/${draft.id}`}
                              title={title(draft)}
                              className="min-w-0 flex-1 truncate hover:underline"
                            >
                              {draft.status === "generating" ? "Writing..." : title(draft)}
                            </Link>
                            <StatusBadge draft={draft} />
                          </div>
                          {error ? (
                            <p className="truncate text-xs text-destructive" title={error}>
                              {error}
                            </p>
                          ) : null}
                        </li>
                      );
                    })}
                  </ul>
                ) : run.drafts_created > 0 ? (
                  <span className="tabular-nums">
                    {run.drafts_created} {run.drafts_created === 1 ? "draft" : "drafts"}
                  </span>
                ) : (
                  <span
                    className={cn(
                      "block truncate",
                      state.tone === "negative" ? "text-destructive" : "text-muted-foreground",
                    )}
                    title={run.note ?? undefined}
                  >
                    {run.note ?? "Nothing to write about"}
                  </span>
                )}
                {run.note && run.drafts_created > 0 ? (
                  <p className="pt-1 text-xs text-muted-foreground">{run.note}</p>
                ) : null}
              </div>
            </li>
          );
        })}
      </ul>
    </div>
  );
}

/**
 * One dot per scheduled night, coloured by that night's worst run. A hollow dot
 * is a night with no run for this Page: the cron did not fire, or the Page was
 * off. A manual run lands on its own day, like the log groups it.
 */
function Nights({
  nights,
  runs,
  made,
  now,
}: {
  nights: Date[];
  runs: AutoDraftRun[];
  made: (runId: number) => Draft[];
  now: Date | null;
}) {
  return (
    <span className="flex items-center gap-1.5">
      {nights.map((night) => {
        const iso = night.toISOString();
        const day = dayKey(iso);
        const state = worst(
          runs
            .filter((run) => dayKey(run.created_at) === day)
            .map((run) => runState(run, made(run.id), now)),
        );
        return (
          <span
            key={day}
            title={`${dayHeading(iso)}: ${state ? `${state.label}. ${state.why}` : "No run"}`}
            className={cn(
              "size-2.5 rounded-full",
              state === null ? "border border-muted-foreground/40" : DOT[state.tone],
            )}
          />
        );
      })}
    </span>
  );
}

const DOT: Record<StatusTone, string> = {
  negative: "bg-red-500",
  waiting: "bg-blue-500",
  busy: "bg-gold animate-pulse",
  neutral: "bg-muted-foreground/40",
  positive: "bg-green-500",
};

/** One source's cell: what is left, drawn, or "Off" when the source is off. */
function Left({
  count,
  best,
  state,
}: {
  count: number | null;
  best: number;
  state: PoolState | null;
}) {
  if (state === null) {
    return <td className="px-5 py-3 text-[13px] text-muted-foreground/60">Off</td>;
  }
  return (
    <td className="px-5 py-3" title={state.why}>
      <div className="flex items-center gap-2.5">
        <span
          className={cn(
            "w-8 shrink-0 text-right text-[13px] font-medium tabular-nums",
            state.tone === "negative" ? "text-destructive" : null,
          )}
        >
          {count ?? "-"}
        </span>
        <Bar share={(count ?? 0) / best} tone={state.tone} />
      </div>
    </td>
  );
}

/** One figure of the summary line: the number carries the weight, the word does not. */
function Figure({ value, label }: { value: string; label: string }) {
  return (
    <span>
      <span className="font-semibold tabular-nums text-foreground">{value}</span> {label}
    </span>
  );
}

/**
 * How much material a Page has left, drawn.
 *
 * A number alone makes the reader compare seven figures; a bar makes the short
 * one obvious without reading any of them. Tinted by the same state the pill
 * carries, so colour is stated twice on the row rather than inventing a third
 * scale.
 */
function Bar({ share, tone }: { share: number; tone: StatusTone }) {
  const fill =
    tone === "negative"
      ? "bg-destructive"
      : tone === "waiting"
        ? "bg-gold"
        : tone === "neutral"
          ? "bg-muted-foreground/30"
          : "bg-foreground/35";

  return (
    <span className="h-1.5 min-w-0 flex-1 overflow-hidden rounded-full bg-foreground/[0.07]">
      <span
        className={cn("block h-full origin-left rounded-full transition-transform", fill)}
        style={{ transform: `scaleX(${Math.max(0, Math.min(1, share))})` }}
      />
    </span>
  );
}

/**
 * Now, to the minute, or null before hydration.
 *
 * A clock read during render is a hydration mismatch, and reading it in an
 * effect is a cascading render - `useSyncExternalStore` is the shape React
 * provides for exactly this: the server snapshot is null, so the first paint
 * agrees with the server, and the client subscribes to a ticking store.
 *
 * The snapshot is the minute index rather than a `Date`, because `getSnapshot`
 * must return a value that does not change between renders within the same
 * tick. A fresh `Date` fails that and re-renders forever.
 */
function useMinuteClock(): Date | null {
  const minute = useSyncExternalStore(
    (onChange) => {
      const timer = setInterval(onChange, 60_000);
      return () => clearInterval(timer);
    },
    () => Math.floor(Date.now() / 60_000),
    () => null,
  );
  return minute === null ? null : new Date(minute * 60_000);
}
