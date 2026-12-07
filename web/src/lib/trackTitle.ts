/** A track's title as Tidal shows it: the name plus its remix / edit
 *  label in parentheses, e.g. "Ghost (Extended Mix)". Several mixes of
 *  one song share a `name`, so anything that shows a track to the user,
 *  or hands it to Last.fm or the OS media controls, should use this. */
export function trackTitle(track: {
  name: string;
  version?: string | null;
}): string {
  const version = track.version?.trim();
  return version ? `${track.name} (${version})` : track.name;
}
