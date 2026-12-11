import { useEffect, useMemo, useState } from "react";
import { useApi, mutateApiCache } from "@/hooks/useApi";
import { queryKeys } from "@/api/queryKeys";
import {
  Disc3,
  Download,
  Folder,
  Heart,
  Home,
  Library as LibraryIcon,
  List,
  ListMusic,
  Loader2,
  Plus,
  User,
} from "lucide-react";
import { Link, Navigate, useParams } from "react-router-dom";
import { api } from "@/api/client";
import type {
  Album,
  Artist,
  FavoriteKind,
  Playlist,
  PlaylistFolder,
  Track,
} from "@/api/types";
import type { OnDownload } from "@/api/download";
import { Grid } from "@/components/Grid";
import { Input } from "@/components/ui/input";
import { Button } from "@/components/ui/button";
import { CreateFolderDialog } from "@/components/CreateFolderDialog";
import { CreatePlaylistDialog } from "@/components/CreatePlaylistDialog";
import { MediaCard } from "@/components/MediaCard";
import { MediaListRow } from "@/components/MediaListRow";
import { ViewToggle, type ViewMode } from "@/components/ViewToggle";
import {
  FormatFilter,
  type AudioFormat,
  hasAnyFormatTags,
  matchesFormat,
} from "@/components/FormatFilter";
import { TrackList } from "@/components/TrackList";
import { VirtualCardGrid } from "@/components/VirtualCardGrid";
import { VirtualList } from "@/components/VirtualList";
import { EmptyState } from "@/components/EmptyState";
import { GridSkeleton, TrackListSkeleton } from "@/components/Skeletons";
import { useToast } from "@/components/toast";
import {
  DropdownMenu,
  DropdownMenuContent,
  DropdownMenuItem,
  DropdownMenuLabel,
  DropdownMenuSeparator,
  DropdownMenuTrigger,
} from "@/components/ui/dropdown-menu";
import { cn } from "@/lib/utils";

type Section = "albums" | "artists" | "playlists" | "tracks";
type Sort = "recent" | "alpha";
type View = ViewMode;

const VIEW_KEY_PREFIX = "tideway:library-view:";

/** A `MediaListRow` (48px cover plus py-2) and the 2px gap under it. */
const LIST_ROW_HEIGHT_PX = 66;

function loadView(section: Section): View {
  try {
    const v = localStorage.getItem(VIEW_KEY_PREFIX + section);
    return v === "list" ? "list" : "grid";
  } catch {
    return "grid";
  }
}

function saveView(section: Section, view: View): void {
  try {
    localStorage.setItem(VIEW_KEY_PREFIX + section, view);
  } catch {
    /* storage full or disabled */
  }
}

const META: Record<
  Section,
  { title: string; icon: typeof Disc3; emptyHint: string }
> = {
  albums: {
    title: "Albums",
    icon: Disc3,
    emptyHint: "Albums you favorite in Tidal will appear here.",
  },
  artists: {
    title: "Artists",
    icon: User,
    emptyHint: "Artists you follow in Tidal will appear here.",
  },
  playlists: {
    title: "Playlists",
    icon: ListMusic,
    emptyHint: "Your own + favorited Tidal playlists will appear here.",
  },
  tracks: {
    title: "Liked Songs",
    icon: Heart,
    emptyHint: "Tracks you heart in Tidal will appear here.",
  },
};

type LibraryItem = Album | Artist | Playlist | Track;

// The SWR cache lane each favorite kind feeds, so an unfavorite can
// drop the item from the cached list (not just the live render) and a
// later remount reads the corrected list with no stale-flash. `mix`
// has no library section, so it's intentionally absent.
const LIBRARY_CACHE_KEY: Partial<Record<FavoriteKind, string>> = {
  album: queryKeys.libraryAlbums,
  artist: queryKeys.libraryArtists,
  playlist: queryKeys.libraryPlaylists,
  track: queryKeys.libraryTracks,
};

export function Library({ onDownload }: { onDownload: OnDownload }) {
  const { section = "albums" } = useParams<{ section: string }>();
  // Guard against stale bookmarks like /library/typo — without this the
  // destructure of META[type] throws a TypeError that crashes the Shell
  // with no error boundary in its path.
  if (!(section in META)) {
    return <Navigate to="/library/albums" replace />;
  }
  const type = section as Section;
  const { title, emptyHint } = META[type];
  // Which favorites set this section mirrors, so an unlike / unfollow
  // on a card here can drop it from the list immediately.
  const favoriteKind: FavoriteKind =
    type === "albums"
      ? "album"
      : type === "artists"
        ? "artist"
        : type === "playlists"
          ? "playlist"
          : "track";

  const [folders, setFolders] = useState<PlaylistFolder[]>([]);
  // Ids the user unfavorited this session, so the card leaves the grid
  // the instant they click instead of lingering until the SWR list's
  // 30s TTL or a tab refocus refetches. This drives the *live* render;
  // the matching SWR cache entry is corrected in parallel (see the
  // toggle handler) so a remount doesn't flash the card back. Keyed by
  // `${kind}:${id}` so a removed album id can't accidentally hide an
  // artist sharing that id. Re-favoriting deletes the key, so the card
  // returns. Owned playlists never enter here (they aren't favorite
  // toggles), so they're safe.
  const [removed, setRemoved] = useState<Set<string>>(() => new Set());
  const [filter, setFilter] = useState("");
  const [sort, setSort] = useState<Sort>("recent");
  const [view, setView] = useState<View>(() => loadView(type));
  // Format filter is ephemeral (per session), not persisted — it acts
  // like a sort, not a hard preference. Resets to "all" when the user
  // changes sections.
  const [format, setFormat] = useState<AudioFormat>("all");
  useEffect(() => {
    setFormat("all");
  }, [type]);

  // Rehydrate the view pref when switching sections — each section has
  // its own persisted preference (albums can be grid while playlists
  // is list, matching streaming-service UX).
  useEffect(() => {
    setView(loadView(type));
  }, [type]);

  const changeView = (v: View) => {
    setView(v);
    saveView(type, v);
  };

  // Library content goes through the SWR cache with a short 30s TTL —
  // long enough that tab-switching between sections feels instant, short
  // enough that a like/unlike from elsewhere in the app shows up on the
  // next tab visit instead of sitting stale for the default 5 minutes.
  // Each section has its own cache lane keyed by the type.
  const itemsCacheKey =
    type === "albums"
      ? queryKeys.libraryAlbums
      : type === "artists"
        ? queryKeys.libraryArtists
        : type === "playlists"
          ? queryKeys.libraryPlaylists
          : queryKeys.libraryTracks;
  const itemsFetcher = (): Promise<LibraryItem[]> =>
    type === "albums"
      ? api.library.albums()
      : type === "artists"
        ? api.library.artists()
        : type === "playlists"
          ? api.library.playlists()
          : api.library.tracks();
  const { data, error: loadError } = useApi<LibraryItem[]>(
    itemsFetcher,
    [type],
    { cacheKey: itemsCacheKey, ttlMs: 30 * 1000 },
  );

  // Reset transient UI state when the section changes — these don't
  // come from the SWR cache, they're per-mount UI choices.
  useEffect(() => {
    setFilter("");
  }, [type]);

  // Real-time removal: when any favorite is toggled — including a card
  // on this very page — update the `removed` overlay so the grid drops
  // (or restores) that one card without waiting for a refetch.
  useEffect(() => {
    const onToggled = (e: Event) => {
      const detail = (
        e as CustomEvent<{
          kind: FavoriteKind;
          id: string;
          favorited: boolean;
        }>
      ).detail;
      if (!detail) return;
      const key = `${detail.kind}:${detail.id}`;
      setRemoved((prev) => {
        const present = prev.has(key);
        // favorited → key absent; unfavorited → key present. Bail if
        // already in the right state to avoid a needless re-render.
        if (detail.favorited === !present) return prev;
        const next = new Set(prev);
        if (detail.favorited) next.delete(key);
        else next.add(key);
        return next;
      });
      // Keep the SWR cache in step on unfavorite so a remount reads a
      // list that already excludes the item (no flash before the
      // revalidate). Re-favoriting can't re-add it here — we don't hold
      // the full item object — but the on-mount revalidate restores it.
      if (!detail.favorited) {
        const cacheKey = LIBRARY_CACHE_KEY[detail.kind];
        if (cacheKey) {
          mutateApiCache<LibraryItem[]>(cacheKey, (prev) =>
            prev.filter((it) => String(it.id) !== detail.id),
          );
        }
      }
    };
    window.addEventListener("tideway:favorite-toggled", onToggled);
    return () =>
      window.removeEventListener("tideway:favorite-toggled", onToggled);
  }, []);

  // Folders are only relevant on /library/playlists. Small payload +
  // mutation-coupled (CreateFolderDialog calls `refreshFolders` after
  // an add), so we leave them on a raw fetch instead of routing them
  // through the SWR cache. The Library page is the only consumer, so
  // a stale entry isn't worth designing invalidation around.
  useEffect(() => {
    if (type !== "playlists") {
      setFolders([]);
      return;
    }
    let cancelled = false;
    api.library.folders
      .list("root")
      .then((f) => {
        if (!cancelled) setFolders(f);
      })
      .catch(() => {
        /* folders are optional — silent */
      });
    return () => {
      cancelled = true;
    };
  }, [type]);

  const refreshFolders = async () => {
    try {
      const f = await api.library.folders.list("root");
      setFolders(f);
    } catch {
      /* silent */
    }
  };

  const filtered = useMemo(() => {
    if (!data) return [];
    const q = filter.trim().toLowerCase();
    let base = q
      ? data.filter((item) =>
          [
            "name" in item ? item.name : "",
            "artists" in item && item.artists
              ? item.artists.map((a) => a.name).join(" ")
              : "",
            "creator" in item && item.creator ? item.creator : "",
          ]
            .join(" ")
            .toLowerCase()
            .includes(q),
        )
      : data;
    // Drop anything the user just unfavorited this session (see
    // `removed`) so the grid reflects the click without a refetch.
    if (removed.size > 0) {
      base = base.filter((item) => !removed.has(`${favoriteKind}:${item.id}`));
    }
    // Audio-format filter. Only applies to sections whose items have
    // format tags (albums + tracks); artists / playlists ignore it
    // because the tags aren't meaningful at their level.
    if (format !== "all" && (type === "albums" || type === "tracks")) {
      base = base.filter((item) =>
        matchesFormat(item as { media_tags?: string[] }, format),
      );
    }
    if (sort === "alpha") {
      return [...base].sort((a, b) =>
        ("name" in a ? a.name : "").localeCompare("name" in b ? b.name : ""),
      );
    }
    return base; // "recent" — backend already returns newest-first
  }, [data, filter, sort, format, type, removed, favoriteKind]);

  // Hide the format filter entirely when the dataset has no tagged
  // items — otherwise it'd be a dead row of chips.
  const showFormatFilter =
    (type === "albums" || type === "tracks") &&
    data != null &&
    hasAnyFormatTags(data as Array<{ media_tags?: string[] }>);

  return (
    <div>
      <div className="mb-6 flex flex-wrap items-center justify-end gap-4">
        <div className="flex items-center gap-2">
          {type === "tracks" && data && data.length > 0 && (
            <DownloadAllTracks tracks={data as Track[]} />
          )}
          {type === "playlists" && (
            <>
              <CreateFolderDialog
                onCreated={refreshFolders}
                trigger={
                  <Button variant="outline" size="sm">
                    <Folder className="h-4 w-4" /> New folder
                  </Button>
                }
              />
              <CreatePlaylistDialog
                trigger={
                  <Button variant="outline" size="sm">
                    <Plus className="h-4 w-4" /> New playlist
                  </Button>
                }
              />
            </>
          )}
          <Input
            value={filter}
            onChange={(e) => setFilter(e.target.value)}
            placeholder="Filter…"
            className="h-9 max-w-xs"
          />
          <SortMenu sort={sort} onSort={setSort} />
          {type !== "tracks" && (
            <ViewToggle view={view} onChange={changeView} />
          )}
        </div>
      </div>

      {showFormatFilter && (
        <div className="mb-4">
          <FormatFilter value={format} onChange={setFormat} />
        </div>
      )}

      {loadError && (
        <div className="rounded-lg border border-destructive/30 bg-destructive/5 p-6 text-sm text-destructive">
          Couldn't load library: {loadError.message}
        </div>
      )}

      {!data &&
        !loadError &&
        (type === "tracks" ? <TrackListSkeleton /> : <GridSkeleton />)}

      {data && data.length === 0 && (
        <EmptyState
          icon={LibraryIcon}
          title={`No ${title.toLowerCase()} yet`}
          description={
            type === "playlists"
              ? "Create one below, or favorite a Tidal playlist to see it here."
              : emptyHint
          }
          action={
            type === "playlists" ? (
              <CreatePlaylistDialog
                trigger={
                  <Button variant="secondary" size="sm">
                    <Plus className="h-4 w-4" /> New playlist
                  </Button>
                }
              />
            ) : (
              <Button asChild variant="secondary" size="sm">
                <Link to="/">
                  <Home className="h-4 w-4" /> Browse Home
                </Link>
              </Button>
            )
          }
        />
      )}

      {data && data.length > 0 && filtered.length === 0 && (
        <EmptyState
          icon={LibraryIcon}
          title="No matches"
          description={`Nothing matches "${filter}".`}
        />
      )}

      {data && filtered.length > 0 && type === "tracks" && (
        <TrackList tracks={filtered as Track[]} onDownload={onDownload} />
      )}

      {data && filtered.length > 0 && type !== "tracks" && (
        <>
          {type === "playlists" && folders.length > 0 && (
            // Folders render as their own row above the playlist grid —
            // matches the filesystem mental model (directories above
            // files) and keeps the folder affordance visible without
            // requiring a click-to-expand. Click a folder → drills
            // into its detail page.
            <div className="mb-8">
              <h2 className="mb-3 text-xs font-semibold uppercase tracking-wider text-muted-foreground">
                Folders
              </h2>
              <Grid>
                {folders.map((f) => (
                  <FolderCard key={f.id} folder={f} />
                ))}
              </Grid>
            </div>
          )}
          {/* Both views mount only what's near the viewport. A library
              of a few thousand favorites otherwise mounts every card,
              and scrolling, filtering and favorite refreshes all pay
              for the whole set. */}
          {view === "grid" ? (
            <VirtualCardGrid
              items={filtered as (Album | Artist | Playlist)[]}
              itemKey={(item) => String(item.id)}
              renderItem={(item) => (
                <MediaCard item={item} onDownload={onDownload} />
              )}
            />
          ) : (
            <VirtualList
              count={filtered.length}
              estimateSize={LIST_ROW_HEIGHT_PX}
              rowKey={(i) => String(filtered[i].id)}
              renderRow={(i) => (
                <div className="pb-0.5">
                  <MediaListRow
                    item={filtered[i] as Album | Artist | Playlist}
                    onDownload={onDownload}
                  />
                </div>
              )}
            />
          )}
        </>
      )}
    </div>
  );
}

function FolderCard({ folder }: { folder: PlaylistFolder }) {
  return (
    <Link
      to={`/library/folder/${encodeURIComponent(folder.id)}`}
      className="group flex flex-col gap-3 rounded-lg bg-card p-4 transition-colors hover:bg-accent"
    >
      <div className="flex aspect-square items-center justify-center rounded-md bg-secondary">
        <Folder className="h-16 w-16 text-muted-foreground transition-colors group-hover:text-foreground" />
      </div>
      <div className="min-w-0">
        <div className="truncate font-semibold">{folder.name}</div>
        <div className="truncate text-xs text-muted-foreground">
          {folder.num_items} {folder.num_items === 1 ? "item" : "items"}
        </div>
      </div>
    </Link>
  );
}

function DownloadAllTracks({ tracks }: { tracks: Track[] }) {
  const toast = useToast();
  const [busy, setBusy] = useState(false);
  const run = async () => {
    if (busy || tracks.length === 0) return;
    setBusy(true);
    try {
      const res = await api.downloads.enqueueBulk(
        tracks.map((t) => ({ kind: "track" as const, id: t.id })),
      );
      toast.show({
        kind: "success",
        title: `Queueing ${res.submitted} tracks`,
        description: "Running in the background.",
      });
    } catch (err) {
      toast.show({
        kind: "error",
        title: "Couldn't download all",
        description: err instanceof Error ? err.message : String(err),
      });
    } finally {
      setBusy(false);
    }
  };
  return (
    <Button size="sm" variant="outline" onClick={run} disabled={busy}>
      {busy ? (
        <Loader2 className="h-4 w-4 animate-spin" />
      ) : (
        <Download className="h-4 w-4" />
      )}
      Download all
    </Button>
  );
}

function SortMenu({ sort, onSort }: { sort: Sort; onSort: (s: Sort) => void }) {
  return (
    <DropdownMenu>
      <DropdownMenuTrigger asChild>
        <Button variant="outline" size="sm">
          <List className="h-4 w-4" />
          {sort === "alpha" ? "A–Z" : "Recent"}
        </Button>
      </DropdownMenuTrigger>
      <DropdownMenuContent align="end">
        <DropdownMenuLabel>Sort by</DropdownMenuLabel>
        <DropdownMenuSeparator />
        <DropdownMenuItem onSelect={() => onSort("recent")}>
          <span className={cn(sort === "recent" ? "text-primary" : "")}>
            Recently added
          </span>
        </DropdownMenuItem>
        <DropdownMenuItem onSelect={() => onSort("alpha")}>
          <span className={cn(sort === "alpha" ? "text-primary" : "")}>
            Alphabetical
          </span>
        </DropdownMenuItem>
      </DropdownMenuContent>
    </DropdownMenu>
  );
}
