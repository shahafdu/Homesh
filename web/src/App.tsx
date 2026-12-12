import { useCallback, useEffect, useState } from "react";
import { api, ApiError, type AuthState, type Health } from "./api";
import Ai from "./Ai";
import {
  claimDeviceLink,
  dismissUpgrade,
  login,
  logout,
  passkeysSupported,
  register,
  shouldOfferUpgrade,
  upgradePasskey,
} from "./auth";
import Browser from "./Browser";
import Player from "./Player";
import Settings from "./Settings";
import Inbox from "./Inbox";
import { listMessages } from "./notifyApi";
import Sources from "./Sources";
import Slideshow, { SlideshowSetup } from "./Slideshow";
import Boundary from "./Boundary";
import type { ShowSettings } from "./slideshowSettings";
import FileActions from "./FileActions";
import LinkDevice from "./LinkDevice";
import People from "./People";
import Playlists from "./Playlists";
import PlayTo from "./PlayTo";
import Viewer from "./Viewer";
import Zones from "./Zones";
import { usePlayer } from "./usePlayer";
import { useRoomActivity } from "./rooms";
import type { FileEntry } from "./library";
import { applyPrefs, DEFAULT_PREFS, getPrefs, savePrefs, type Prefs } from "./prefs";

/** "build 2026.09.19" from "2026.09.19-85df90c". The date is what a person can
 *  compare between the PC and the standby; the commit is in the tooltip. */
function buildLabel(stamp: string): string {
  const date = /^(\d{4}\.\d{2}\.\d{2})-/.exec(stamp);
  return date ? `build ${date[1]}` : `build ${stamp}`;
}

export default function App() {
  const [state, setState] = useState<AuthState | null>(null);
  const [health, setHealth] = useState<Health | null>(null);
  const [prefs, setPrefs] = useState<Prefs>(DEFAULT_PREFS);
  const [showSettings, setShowSettings] = useState(false);
  const [showInbox, setShowInbox] = useState(false);
  const [unread, setUnread] = useState(0);
  const [showSources, setShowSources] = useState(false);
  // Setting one up, and then running one. Two states rather than one,
  // because the room picker can be reached from the setup screen and the
  // slideshow itself may never start here at all.
  const [settingUp, setSettingUp] = useState<{ path: string; name: string } | null>(null);
  const [showing, setShowing] = useState<
    { ids: string[]; settings: ShowSettings; folder: string } | null
  >(null);
  const [sendShow, setSendShow] = useState<
    { ids: string[]; settings: ShowSettings; label: string; folder: string } | null
  >(null);
  const player = usePlayer();
  const rooms = useRoomActivity();
  const [viewing, setViewing] = useState<{ files: FileEntry[]; startId: string } | null>(null);
  const closeViewer = useCallback(() => setViewing(null), []);
  const [showZones, setShowZones] = useState(false);
  const [showPeople, setShowPeople] = useState(false);
  const [showAi, setShowAi] = useState(false);
  const closeAi = useCallback(() => setShowAi(false), []);
  // false, or true for the list of playlists, or the id of one to open. The
  // player bar opens a specific playlist; the toolbar opens all of them.
  const [showPlaylists, setShowPlaylists] = useState<boolean | string>(false);
  const [linking, setLinking] = useState(false);
  const [actionsFor, setActionsFor] = useState<{
    file: FileEntry;
    siblings: FileEntry[];
    /** Where the file lives, when it was reached by searching rather than by
     *  standing in its folder. */
    foundAt?: string;
  } | null>(null);
  // A request to show a file where it lives. Held here because the browser owns
  // navigation and the actions sheet does not.
  const [reveal, setReveal] = useState<{ path: string; itemId: string } | null>(null);
  // An invite link is how somebody else joins, so it is read before anything
  // else decides which screen to show.
  const invite = new URLSearchParams(window.location.search).get("invite");
  const [sendTo, setSendTo] = useState<{ file: FileEntry; siblings: FileEntry[] } | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);
  const [aboutStandby, setAboutStandby] = useState(false);
  // Whether to offer swapping this device's old passkey for one that works on
  // the standby as well.
  const [upgradeFor, setUpgradeFor] = useState(false);

  const refresh = useCallback(async () => {
    const [s, h] = await Promise.all([
      api.get<AuthState>("/api/auth/state"),
      api.get<Health>("/api/health"),
    ]);
    setState(s);
    setHealth(h);

    if (s.authenticated) {
      void shouldOfferUpgrade().then(setUpgradeFor);
      // Preferences live on the account, so they arrive with the session rather
      // than being re-chosen on every device.
      const p = await getPrefs();
      setPrefs(p);
      applyPrefs(p);
    } else {
      applyPrefs(DEFAULT_PREFS);
    }
  }, []);

  useEffect(() => {
    refresh().catch((e) => setError(String(e)));
  }, [refresh]);

  // One look when the app loads; the bell is not polled while it is closed.
  const signedIn = !!state?.authenticated;
  useEffect(() => {
    if (!signedIn) return;
    listMessages()
      .then((list) => setUnread(list.filter((m) => !m.read).length))
      .catch(() => undefined);
  }, [signedIn]);

  // Homesh Connect's "Turn on notifications" opens /#notifications: Settings,
  // at the phone block, already asking for this phone's name. Its "Link this
  // device" opens /#link-device, the same step with notifications left off.
  // Kept until the person has signed in, so a sign-in on the way does not lose it.
  const [connectAsk] = useState<"notify" | "link" | null>(() =>
    window.location.hash === "#notifications" ? "notify"
      : window.location.hash === "#link-device" ? "link" : null);
  const [turnOnAsked, setTurnOnAsked] = useState(() => connectAsk !== null);
  useEffect(() => {
    if (!signedIn || !turnOnAsked) return;
    setShowSettings(true);
    window.history.replaceState(null, "", window.location.pathname + window.location.search);
  }, [signedIn, turnOnAsked]);

  const run = async (fn: () => Promise<void>) => {
    setBusy(true);
    setError(null);
    try {
      await fn();
      await refresh();
    } catch (e) {
      if (e instanceof ApiError) setError(e.message);
      else if (e instanceof Error && e.name === "NotAllowedError")
        setError("Passkey prompt was dismissed or timed out.");
      else setError(e instanceof Error ? e.message : String(e));
    } finally {
      setBusy(false);
    }
  };

  const changePrefs = async (patch: Partial<Prefs>) => {
    // Apply immediately, then persist: waiting on the round trip makes choosing a
    // colour feel broken.
    const next = { ...prefs, ...patch };
    setPrefs(next);
    applyPrefs(next);
    try {
      setPrefs(await savePrefs(patch));
    } catch {
      /* the local change stands; it will re-sync on next load */
    }
  };

  if (!state) {
    return (
      <div className="shell">
        <div className="card">
          <p className="sub">Connecting…</p>
          {error && <div className="error">{error}</div>}
        </div>
      </div>
    );
  }

  if (state.authenticated && state.user) {
    return (
      <div className="app">
        {/* Only where the swap can happen: passkeys are made on the PC, and the
            standby refuses them. */}
        {upgradeFor && health?.role !== "standby" && (
          <div className="upgrade-banner" role="status">
            <span>
              <b>One tap and this device signs in to the standby too.</b> Your
              passkey here was made for the PC alone.
            </span>
            <span className="confirm">
              <button
                className="compact primary"
                disabled={busy}
                onClick={() =>
                  run(async () => {
                    await upgradePasskey();
                    setUpgradeFor(false);
                  })
                }
              >
                Update passkey
              </button>
              <button
                className="compact"
                onClick={() => {
                  dismissUpgrade();
                  setUpgradeFor(false);
                }}
              >
                Not now
              </button>
            </span>
          </div>
        )}
        <Browser
          view={prefs.view}
          onViewChange={(view) => void changePrefs({ view })}
          onOpenSettings={() => setShowSettings(true)}
          onOpenInbox={() => setShowInbox(true)}
          unread={unread}
          onOpenSources={state.user.is_admin ? () => setShowSources(true) : undefined}
          onSlideshow={(path, name) => setSettingUp({ path, name })}
          onOpenZones={() => setShowZones(true)}
          onOpenPlaylists={() => setShowPlaylists(true)}
          onOpenPeople={state.user.is_admin ? () => setShowPeople(true) : undefined}
          onOpenAi={state.user.is_admin ? () => setShowAi(true) : undefined}
          onActions={(file, siblings, foundAt) => setActionsFor({ file, siblings, foundAt })}
          onPlay={player.play}
          onView={(files, index) => {
            // The whole folder, unfiltered. Which of it the arrows move through
            // is the viewer's business now, because the selector there has to be
            // able to widen the list as well as narrow it — filtering here would
            // have thrown away the files it needs to offer.
            setViewing({ files, startId: files[index].item_id });
          }}
          playingId={player.current?.item_id ?? null}
          reveal={reveal}
          onRevealed={() => setReveal(null)}
        />

        {viewing && (
          <Viewer
            files={viewing.files}
            startId={viewing.startId}
            scope={prefs.viewer_scope}
            onScope={(viewer_scope) => void changePrefs({ viewer_scope })}
            onTakeAudio={player.stop}
            onClose={closeViewer}
          />
        )}

        {showZones && <Zones onClose={() => setShowZones(false)} />}
        {showSources && <Sources onClose={() => setShowSources(false)} />}

        {settingUp && (
          <SlideshowSetup
            folder={settingUp.path}
            folderName={settingUp.name}
            onPlayHere={(ids, settings) => {
              const folder = settingUp.path;
              setSettingUp(null);
              setShowing({ ids, settings, folder });
            }}
            onSendToRoom={(ids, settings) => {
              const label = settings.endless
                ? `${settingUp.name} — playing forever`
                : `${settingUp.name} — ${ids.length} photos`;
              const folder = settingUp.path;
              setSettingUp(null);
              setSendShow({ ids, settings, label, folder });
            }}
            onClose={() => setSettingUp(null)}
          />
        )}

        {showing && (
          // Its own boundary, so a slideshow that fails returns to the folder
          // rather than taking the whole app down with it -- and reports what
          // went wrong instead of going white.
          <Boundary what="slideshow" onClose={() => setShowing(null)}>
            <Slideshow
              itemIds={showing.ids}
              settings={showing.settings}
              folder={showing.folder}
              onClose={() => setShowing(null)}
            />
          </Boundary>
        )}
        {showPeople && <People onClose={() => setShowPeople(false)} />}
        {showAi && <Ai onClose={closeAi} onStandby={health?.role === "standby"} />}

        {showPlaylists && (
          <Playlists
            openId={showPlaylists === true ? null : showPlaylists}
            playingId={player.current?.item_id ?? null}
            onPlay={(files, index, origin) => player.play(files, index, "", origin)}
            onSendTo={(files) => {
              // The room picker takes a file and its siblings, so the first
              // track stands for the list and the rest are its siblings —
              // exactly the shape it already knows how to queue.
              if (files.length === 0) return;
              setShowPlaylists(false);
              setSendTo({ file: files[0], siblings: files });
            }}
            onClose={() => setShowPlaylists(false)}
          />
        )}

        {actionsFor && (
          <FileActions
            file={actionsFor.file}
            onReveal={
              // Only offered for a file found by searching; from inside its own
              // folder the command would go nowhere.
              actionsFor.foundAt
                ? () => {
                    setReveal({ path: actionsFor.foundAt as string, itemId: actionsFor.file.item_id });
                    setActionsFor(null);
                  }
                : undefined
            }
            onSendTo={() => {
              // Chained rather than duplicated: the room picker already exists
              // and knows which rooms will accept this kind of file.
              setSendTo(actionsFor);
              setActionsFor(null);
            }}
            onClose={() => setActionsFor(null)}
          />
        )}

        {/* The room picker, carrying a slideshow instead of a file. It already
            knows which rooms exist, which will take a picture and which are
            busy — none of which is about files. */}
        {sendShow && (
          <PlayTo
            file={{ item_id: "", filename: sendShow.label, ext: null, kind: "photo",
                    size: null, mtime: null, available: true }}
            siblings={[]}
            slideshow={{ itemIds: sendShow.ids, settings: sendShow.settings,
                         label: sendShow.label, folder: sendShow.folder }}
            onHere={() => {
              setShowing({
                ids: sendShow.ids,
                settings: sendShow.settings,
                folder: sendShow.folder,
              });
              setSendShow(null);
            }}
            onClose={() => setSendShow(null)}
          />
        )}

        {sendTo && (
          <PlayTo
            file={sendTo.file}
            siblings={sendTo.siblings}
            onHere={() => {
              const audio = sendTo.siblings.filter((f) => f.kind === "audio" && f.available);
              const index = Math.max(0, audio.findIndex((f) => f.item_id === sendTo.file.item_id));
              if (sendTo.file.kind === "audio") player.play(audio, index, "");
              else setViewing({ files: sendTo.siblings, startId: sendTo.file.item_id });
              setSendTo(null);
            }}
            onClose={() => setSendTo(null)}
          />
        )}

        {showInbox && (
          <Inbox onClose={() => setShowInbox(false)} onRead={() => setUnread(0)} />
        )}

        {showSettings && (
          <Settings
            prefs={prefs}
            isAdmin={state.user.is_admin}
            onStandby={health?.role === "standby"}
            turnOnPhone={turnOnAsked}
            linkOnly={connectAsk === "link"}
            onChange={(patch) => void changePrefs(patch)}
            onLinkDevice={() => {
              setShowSettings(false);
              setLinking(true);
            }}
            onClose={() => {
              setShowSettings(false);
              setTurnOnAsked(false);
            }}
          />
        )}

        {linking && <LinkDevice onClose={() => setLinking(false)} />}

        <Player
          state={player.state}
          current={player.current}
          onToggle={player.toggle}
          onSkip={player.skip}
          onSeek={player.seek}
          onVolume={player.setVolume}
          onStop={player.stop}
          shuffle={player.shuffle}
          onShuffle={() => player.setShuffle(!player.shuffle)}
          onOpenOrigin={() => {
            const origin = player.state.origin;
            if (!origin) return;
            // Back to where the music came from: the playlist reopened at the
            // list you are hearing, or the folder browsed to.
            if (origin.kind === "playlist") setShowPlaylists(origin.id);
            else setReveal({ path: origin.id, itemId: player.current?.item_id ?? "" });
          }}
        />

        {health?.role === "standby" && aboutStandby && (
          /* On the standby playlists and settings still change and are carried
             back; accounts, access, rooms and folders wait. Files that live only
             on the PC or the RAID will not play, and that is the most likely
             surprise, so it is the one named. */
          <div className="standby-banner" role="status" onClick={() => setAboutStandby(false)}>
            <b>The PC is off.</b> You are on the standby: browsing, searching,
            Drive files and playlists all work, and changes to playlists and your
            settings are carried back. Files kept only on the PC will not play
            until it is on.
          </div>
        )}

        <footer className="footer">
          {/* Which machine is answering, said all the time rather than only when
              it is the unusual one. The two look identical otherwise, and "why
              does this not play" has a different answer on each: on the PC
              everything plays, on the standby only what is on Drive does.
              Pressing the standby's says what that means in full. */}
          {health?.role === "standby" ? (
            <button
              className="status standby-status"
              onClick={() => setAboutStandby((v) => !v)}
              title="The PC is off, so the standby on Oracle is answering. Press for what that means."
            >
              <span className="dot standby" />
              Remote · Oracle standby · PC offline
              {health.version && ` · ${buildLabel(health.version)}`}
            </button>
          ) : (
            <span
              className="status"
              title={`Signed in as ${state.user.display_name} · build ${health?.version ?? "…"} · database ${health?.database ?? "…"}`}
            >
              <span className={`dot${health?.status === "ok" ? "" : " bad"}`} />
              {health === null
                ? "Connecting…"
                : health.status === "ok"
                  ? `Local · your PC · ${buildLabel(health.version)}`
                  : `Your PC · database ${health.database}`}
            </span>
          )}

          {/* Clickable, because the next thing anybody wants after reading it is
              to see which room — and pressing the text that told you is the
              obvious way to ask. */}
          <button
            className="rooms-status"
            onClick={() => setShowZones(true)}
            title="Open the control tower"
          >
            <span className={`dot${rooms.playing.length ? " live" : ""}`} />
            {rooms.playing.length === 0
              ? "Nothing playing"
              : rooms.playing.length === 1
                ? `1 room playing · ${rooms.playing[0].name}`
                : `${rooms.playing.length} rooms playing`}
          </button>
          <button className="linklike" disabled={busy} onClick={() => run(logout)}>
            Sign out
          </button>
        </footer>
      </div>
    );
  }

  if (invite) {
    return (
      <AcceptInvite
        code={invite}
        busy={busy}
        error={error}
        onAccept={() => run(() => register("", "", null, invite))}
      />
    );
  }

  return state.has_users ? (
    <SignIn
      busy={busy}
      error={error}
      onSignIn={() =>
        run(login)
      }
    />
  ) : (
    <FirstRun busy={busy} error={error} onRegister={(h, d, c) => run(() => register(h, d, c))} />
  );
}

/** The screen an invited person lands on, on their own device.
 *
 * They choose nothing: the name and the access were decided by whoever invited
 * them, so the only action is to create a passkey.
 */
function AcceptInvite(props: {
  code: string;
  busy: boolean;
  error: string | null;
  onAccept: () => void;
}) {
  const [who, setWho] = useState<{ display_name: string } | null>(null);
  const [invalid, setInvalid] = useState(false);

  useEffect(() => {
    api
      .get<{ display_name: string }>(`/api/auth/invite/${encodeURIComponent(props.code)}`)
      .then(setWho)
      .catch(() => setInvalid(true));
  }, [props.code]);

  if (invalid) {
    return (
      <div className="shell">
        <div className="card">
          <h1>That invitation has expired</h1>
          <p className="sub">Ask whoever invited you to send a new one.</p>
        </div>
      </div>
    );
  }

  return (
    <div className="shell">
      <div className="card">
        <h1>Welcome{who ? `, ${who.display_name}` : ""}</h1>
        <p className="sub">
          Create a passkey on this device to finish. There is no password to choose
          or remember.
        </p>

        <button disabled={props.busy || !who || !passkeysSupported()} onClick={props.onAccept}>
          {props.busy ? "Waiting for passkey…" : "Create passkey"}
        </button>

        {!passkeysSupported() && (
          <div className="error">This browser does not support passkeys.</div>
        )}
        {props.error && <div className="error">{props.error}</div>}

        <div className="hint">
          Use the device you will actually watch on — a passkey belongs to the device
          that creates it.
        </div>
      </div>
    </div>
  );
}

function SignIn(props: { busy: boolean; error: string | null; onSignIn: () => void }) {
  const [useCode, setUseCode] = useState(false);
  const [code, setCode] = useState("");
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);

  // Passkeys need a secure context. On a phone reaching this server over plain
  // http there is no navigator.credentials at all, so offering only the passkey
  // button would be a dead end with no explanation on it.
  const canPasskey = passkeysSupported();

  if (useCode) {
    return (
      <div className="shell">
        <div className="card">
          <h1>Enter your code</h1>
          <p className="sub">
            On a device already signed in, open <b>Settings → Use on another
            device</b>.
          </p>

          <input
            className="code-input"
            value={code}
            placeholder="ABCD2345"
            autoCapitalize="characters"
            autoCorrect="off"
            spellCheck={false}
            onChange={(e) => setCode(e.target.value.toUpperCase())}
          />

          <button
            disabled={busy || code.trim().length < 8}
            onClick={async () => {
              setBusy(true);
              setError(null);
              try {
                await claimDeviceLink(code.trim());
                window.location.reload();
              } catch (e) {
                setError(e instanceof ApiError ? e.message : String(e));
              } finally {
                setBusy(false);
              }
            }}
          >
            {busy ? "Checking…" : "Sign in"}
          </button>

          {error && <div className="error">{error}</div>}

          <button className="linkish" onClick={() => setUseCode(false)}>
            Use a passkey instead
          </button>
        </div>
      </div>
    );
  }

  return (
    <div className="shell">
      <div className="card">
        <h1>Homesh</h1>
        <p className="sub">Sign in with your passkey.</p>

        <button disabled={props.busy || !canPasskey} onClick={props.onSignIn}>
          {props.busy ? "Waiting for passkey…" : "Sign in"}
        </button>

        {!canPasskey && (
          <div className="hint">
            This connection cannot use passkeys — they need https, or the server
            opened on the machine it runs on. Use a code from a device that is
            already signed in.
          </div>
        )}
        {props.error && <div className="error">{props.error}</div>}

        <button className="linkish" onClick={() => setUseCode(true)}>
          Use a code
        </button>
      </div>
    </div>
  );
}

function FirstRun(props: {
  busy: boolean;
  error: string | null;
  onRegister: (handle: string, displayName: string, code: string) => void;
}) {
  const [handle, setHandle] = useState("");
  const [displayName, setDisplayName] = useState("");
  const [code, setCode] = useState("");

  const ready = handle.trim() !== "" && displayName.trim() !== "" && code.trim() !== "";

  return (
    <div className="shell">
      <div className="card">
        <h1>Set up Homesh</h1>
        <p className="sub">No accounts exist yet. Create the first one — it becomes the admin.</p>

        <label htmlFor="handle">Username</label>
        <input id="handle" value={handle} autoComplete="username" onChange={(e) => setHandle(e.target.value)} />

        <label htmlFor="display">Display name</label>
        <input id="display" value={displayName} onChange={(e) => setDisplayName(e.target.value)} />

        <label htmlFor="code">Bootstrap code</label>
        <input
          id="code"
          value={code}
          placeholder="from the server log"
          onChange={(e) => setCode(e.target.value)}
        />

        <button
          disabled={props.busy || !ready || !passkeysSupported()}
          onClick={() => props.onRegister(handle.trim(), displayName.trim(), code.trim())}
        >
          {props.busy ? "Waiting for passkey…" : "Create passkey"}
        </button>

        {props.error && <div className="error">{props.error}</div>}

        <div className="hint">
          Find the code with <code>docker compose logs api</code>. It is regenerated on every
          restart and retired once the first account exists.
        </div>
      </div>
    </div>
  );
}
