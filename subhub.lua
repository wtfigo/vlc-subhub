--[[
 SubHub - subtitle search for VLC 3.x
 Searches OpenSubtitles, SubDL, Wizdom, Ktuvit, SubtitleCat and generic
 sites, downloads a subtitle, loads it into the player, and can translate
 it in the background with the Claude API.

 Install: run install.ps1 (Windows). It copies this file to
   %APPDATA%\vlc\lua\extensions\subhub.lua
 and the helper to
   %APPDATA%\vlc\lua\extensions\subhub\subhub.py

 Use: VLC menu View > SubHub - subtitle search.

 How it talks to Python: SubHub starts one background helper
 (subhub.py --serve) when the window opens. Requests are JSON files in
 subhub\data\queue, answers are <id>.out files. There is no new process
 (and no console window) for each search, and no network port.

 SECURITY:
 - This file holds no secrets. API keys are read by the Python helper
   from services.json (encrypted with Windows DPAPI).
 - User text (title, IMDb id) goes into a JSON request file, never into
   a command line. The command line has only fixed paths. This
   prevents command injection.
--]]

local VERSION = "0.14.0"

-- { English label, languages, Hebrew label }
local LANG_SETS = {
  { "Hebrew + English", { "he", "en" }, "עברית + אנגלית" },
  { "Hebrew",           { "he" },       "עברית" },
  { "English",          { "en" },       "אנגלית" },
  { "English + Hebrew", { "en", "he" }, "אנגלית + עברית" },
  { "Arabic",           { "ar" },       "ערבית" },
  { "Russian",          { "ru" },       "רוסית" },
  { "French",           { "fr" },       "צרפתית" },
  { "Spanish",          { "es" },       "ספרדית" },
}

-- { English label, code, Hebrew label, dual }. New items go at the end:
-- the saved choice is an index.
local TARGETS = {
  { "Hebrew", "he", "עברית" }, { "English", "en", "אנגלית" }, { "Arabic", "ar", "ערבית" },
  { "Russian", "ru", "רוסית" }, { "French", "fr", "צרפתית" }, { "Spanish", "es", "ספרדית" },
  { "German", "de", "גרמנית" },
  { "Hebrew + original (dual)", "he", "עברית + מקור (כפול)", true },
  { "English + original (dual)", "en", "אנגלית + מקור (כפול)", true },
}

local UI_LANGS = { { "English", "en", "English" }, { "Hebrew", "he", "עברית" } }

local STR = {
  en = {
    title = "Title:", season = "Season:", episode = "Episode:", languages = "Languages:",
    imdb = "IMDb id (optional):", search = "Search", download = "Download + load",
    translate = "Translate to >>", hidehi = "Hide HI (hearing impaired) subtitles",
    sort = "Sort: %s  >", sorted_by = "Sorted by: %s.",
    sort_best = "best match", sort_lang = "language", sort_name = "file name match",
    sort_newest = "newest", sort_downloads = "most downloaded", sort_source = "source",
    auto = "Auto: search + load the best match when a video opens", refresh = "Refresh",
    settings = "Settings...", close = "Close", ui = "Interface:",
    ready = "Ready. Check the title and click Search.",
    loaded_none = "Loaded: no subtitle from SubHub yet.",
    loaded = "Loaded: %s [%s] %s",
    loaded_existing = "Subtitle next to the video: %s",
    loaded_translation = "Loaded: translation (%s)",
    searching = "Searching all sources...",
    searching_bg = "Still searching in the background. Click Refresh in a few seconds.",
    nothing_pending = "Nothing is running.",
    select_first = "Select a result first.",
    preview_btn = "Preview", undo_btn = "Previous subtitle",
    find_btn = "Find and load", next_btn = "Not right? Next", translate_to = "Translate to %s",
    more_btn = "More...", simple_btn = "Simple view",
    simple_ready = "Ready. Click Find and load.",
    simple_exists = "A subtitle is already next to the video (VLC loaded it). Click Find and load again for a new one.",
    simple_inside = "The video already has a %s subtitle (track %s): choose it in Subtitle > Sub Track. Click Find and load again to download anyway.",
    simple_loaded = "%s   (%d of %d. Not right? Click Next.)",
    simple_loaded_last = "%s   (%d of %d)",
    simple_none = "No subtitle found. Click More... to check the title, season and episode.",
    simple_no_lang = "No %s subtitle. The best one is %s from %s: click Translate to %s (about 1 cent).",
    simple_no_next = "No more results. Click More... to see the full list.",
    previewing = "Reading the first lines from %s...",
    preview = "Preview (quality %s%%%s): %s",
    preview_ok = "", preview_warn = ", %s",
    undoing = "Bringing back the previous subtitle...",
    undo_done = "Previous subtitle loaded: %s. Click again to go back.",
    osd_undo = "Previous subtitle loaded",
    downloading = "Downloading from %s...",
    download_failed = "Download failed: %s",
    saved = "Loaded %s [%s] %s  -> saved as %s",
    results = "%d results", hi_hidden = " (%d HI hidden)", no_results = "No results",
    notes = "  Notes: ",
    auto_exists = "Auto: a subtitle already exists, nothing downloaded (%s).",
    auto_none = "Auto: no EXACT or BEST match in %s. Choose a result from the list.",
    auto_prefix = "Auto: ",
    translate_select = "Select a result (or download one first), choose a language, then click Translate.",
    already_lang = "This subtitle is already in %s. Choose another language.",
    estimate = "About %d lines, about $%s with %s. Click Translate again to start.",
    estimate_noprice = "About %d lines (%s, no price known). Click Translate again to start.",
    cached = "This translation is in the cache (free). ",
    translating = "Translating to %s in the background (about 1 minute). Click Refresh to load it.",
    tr_starting = "The translation is starting... Click Refresh again in a few seconds.",
    tr_nostart = "The translation helper did not start. Check Python and subhub\\data\\subhub.log.",
    tr_running = "Translating... %s  Click Refresh again later.",
    tr_done = "Translation loaded: %s",
    tr_failed = "Translation failed: %s",
    tr_unclear = "The translation status is not clear. Try again.",
    settings_open = "The Settings window opens in a few seconds. Save there, then search again.",
    no_settings = "subhub_settings.py was not found. Run install.ps1 again.",
    no_helper = "The helper did not answer in time. Try again.",
    ui_next = "The interface language changes the next time you open SubHub.",
    blocked = "This VLC build blocks: %s. SubHub cannot run the helper.",
    err = "Error: %s",
    sync = "Sync to audio", minus = "-0.5 s", plus = "+0.5 s", savetiming = "Save timing",
    no_sub = "Load a subtitle with SubHub first.",
    offset = "Subtitle offset: %+.1f s (not saved yet). Click Save timing to keep it.",
    timing_saved = "Saved: the subtitle moved by %+.1f s.",
    timing_zero = "The offset is 0. Nothing to save.",
    shifted = "Moved the subtitle by %+.1f s and saved it.",
    sync_started = "Syncing the subtitle to the audio in the background (can take a few minutes). Click Refresh.",
    sync_starting = "Sync is starting... Click Refresh again in a few seconds.",
    sync_running = "Syncing... Click Refresh again later.",
    sync_running_sub = "Syncing to the subtitle inside the video (fast)... Click Refresh again in a moment.",
    sync_running_audio = "Syncing to the audio... Click Refresh again later.",
    sync_done = "Synced to the %s and loaded: %s",
    sync_audio = "audio", sync_track = "subtitle track",
    tr_partial = "The next minutes are translated and loaded. The rest continues (%s). Click Refresh later.",
    sync_failed = "Sync failed: %s",
    update = "New version %s is ready%s. Run install.ps1 to update.",
    update_in = " in %s",
    folder = "Whole folder", speed_a = "Speed 25 -> 23.976", speed_b = "Speed 23.976 -> 25",
    style = "Readable subtitle style",
    embedded_have = "This video already has a %s subtitle inside it: Subtitle menu > track %s.",
    embedded_auto = "Auto: the video already has a %s subtitle inside it (track %s). Nothing downloaded.",
    no_first_lang = "No %s subtitle. %s [%s] can be translated: choose it, then click Translate.",
    quota = "  %s: %s downloads left today.",
    batch_started = "Getting subtitles for every video in this folder, in the background. Click Refresh.",
    batch_starting = "The folder job is starting... Click Refresh again in a few seconds.",
    batch_running = "Folder: %s videos done... Click Refresh again later.",
    batch_done = "Folder done: %s",
    batch_failed = "Folder job failed: %s",
    speed_done = "Speed fixed (%s fps -> %s fps) and saved.",
    style_on = "Readable style is on. It applies from the next video you open.",
    style_off = "Readable style is off. VLC's own style returns with the next video.",
    osd_loaded = "Subtitle loaded: %s",
    osd_translated = "Translation loaded",
    osd_synced = "Subtitle synced",
  },
  he = {
    title = "כותרת:", season = "עונה:", episode = "פרק:", languages = "שפות:",
    imdb = "IMDb (לא חובה):", search = "חיפוש", download = "הורדה וטעינה",
    translate = "תרגום ל- >>", hidehi = "הסתר כתוביות לכבדי שמיעה (HI)",
    sort = "מיון: %s  >", sorted_by = "ממוין לפי: %s.",
    sort_best = "התאמה הכי טובה", sort_lang = "שפה", sort_name = "התאמה לשם הקובץ",
    sort_newest = "החדש ביותר", sort_downloads = "הכי הרבה הורדות", sort_source = "מקור",
    auto = "אוטומטי: חיפוש וטעינה של ההתאמה הטובה כשנפתח סרט", refresh = "רענון",
    settings = "הגדרות...", close = "סגירה", ui = "שפת ממשק:",
    ready = "מוכן. בדוק את הכותרת ולחץ על חיפוש.",
    loaded_none = "נטען: עדיין אין כתובית מ-SubHub.",
    loaded = "נטען: %s [%s] %s",
    loaded_existing = "כתובית ליד הסרט: %s",
    loaded_translation = "נטען: תרגום (%s)",
    searching = "מחפש בכל המקורות...",
    searching_bg = "החיפוש עדיין רץ ברקע. לחץ על רענון בעוד כמה שניות.",
    nothing_pending = "שום דבר לא רץ כרגע.",
    select_first = "בחר קודם תוצאה.",
    preview_btn = "תצוגה מקדימה", undo_btn = "הכתובית הקודמת",
    find_btn = "מצא וטען", next_btn = "לא מתאים? הבאה", translate_to = "תרגם ל%s",
    more_btn = "עוד...", simple_btn = "תצוגה פשוטה",
    simple_ready = "מוכן. לחץ על מצא וטען.",
    simple_exists = "כבר יש כתובית ליד הסרט (VLC טען אותה). לחץ שוב על מצא וטען כדי לקבל חדשה.",
    simple_inside = "בסרט כבר יש כתובית ב%s (רצועה %s): בחר אותה ב-Subtitle > Sub Track. לחץ שוב על מצא וטען כדי להוריד בכל זאת.",
    simple_loaded = "%s   (%d מתוך %d. לא מתאים? לחץ על הבאה.)",
    simple_loaded_last = "%s   (%d מתוך %d)",
    simple_none = "לא נמצאה כתובית. לחץ על עוד... כדי לבדוק את השם, העונה והפרק.",
    simple_no_lang = "אין כתובית ב%s. הכי טובה: %s מ-%s. לחץ על תרגם ל%s (בערך סנט).",
    simple_no_next = "אין עוד תוצאות. לחץ על עוד... כדי לראות את כל הרשימה.",
    previewing = "קורא את השורות הראשונות מ-%s...",
    preview = "תצוגה מקדימה (איכות %s%%%s): %s",
    preview_ok = "", preview_warn = ", %s",
    undoing = "מחזיר את הכתובית הקודמת...",
    undo_done = "הכתובית הקודמת נטענה: %s. לחיצה נוספת מחזירה.",
    osd_undo = "הכתובית הקודמת נטענה",
    downloading = "מוריד מ-%s...",
    download_failed = "ההורדה נכשלה: %s",
    saved = "נטען %s [%s] %s  <- נשמר בשם %s",
    results = "%d תוצאות", hi_hidden = " (%d HI מוסתרות)", no_results = "אין תוצאות",
    notes = "  הערות: ",
    auto_exists = "אוטומטי: כבר יש כתובית, לא הורדתי (%s).",
    auto_none = "אוטומטי: אין התאמה EXACT או BEST ב-%s. בחר תוצאה מהרשימה.",
    auto_prefix = "אוטומטי: ",
    translate_select = "בחר תוצאה (או הורד קודם), בחר שפה ולחץ על תרגום.",
    already_lang = "הכתובית כבר ב%s. בחר שפה אחרת.",
    estimate = "בערך %d שורות, בערך $%s עם %s. לחץ שוב על תרגום כדי להתחיל.",
    estimate_noprice = "בערך %d שורות (%s, אין מחיר ידוע). לחץ שוב על תרגום כדי להתחיל.",
    cached = "התרגום הזה שמור במטמון (בחינם). ",
    translating = "מתרגם ל%s ברקע (כדקה). לחץ על רענון כדי לטעון.",
    tr_starting = "התרגום מתחיל... לחץ שוב על רענון בעוד כמה שניות.",
    tr_nostart = "עוזר התרגום לא עלה. בדוק את Python ואת subhub\\data\\subhub.log.",
    tr_running = "מתרגם... %s  לחץ שוב על רענון אחר כך.",
    tr_done = "התרגום נטען: %s",
    tr_failed = "התרגום נכשל: %s",
    tr_unclear = "מצב התרגום לא ברור. נסה שוב.",
    settings_open = "חלון ההגדרות נפתח בעוד כמה שניות. שמור שם וחפש שוב.",
    no_settings = "הקובץ subhub_settings.py לא נמצא. הרץ שוב את install.ps1.",
    no_helper = "העוזר לא ענה בזמן. נסה שוב.",
    ui_next = "שפת הממשק תשתנה בפעם הבאה שתפתח את SubHub.",
    blocked = "גרסת VLC הזו חוסמת: %s. SubHub לא יכול להפעיל את העוזר.",
    err = "שגיאה: %s",
    sync = "סנכרון לקול", minus = "-0.5 שנ'", plus = "+0.5 שנ'", savetiming = "שמירת תזמון",
    no_sub = "טען קודם כתובית דרך SubHub.",
    offset = "הזזת כתובית: %+.1f שנ' (עוד לא נשמר). לחץ על שמירת תזמון כדי לשמור.",
    timing_saved = "נשמר: הכתובית זזה ב-%+.1f שנ'.",
    timing_zero = "ההזזה היא 0. אין מה לשמור.",
    shifted = "הכתובית זזה ב-%+.1f שנ' ונשמרה.",
    sync_started = "מסנכרן את הכתובית לקול ברקע (יכול לקחת כמה דקות). לחץ על רענון.",
    sync_starting = "הסנכרון מתחיל... לחץ שוב על רענון בעוד כמה שניות.",
    sync_running = "מסנכרן... לחץ שוב על רענון אחר כך.",
    sync_running_sub = "מסנכרן לפי הכתובית שבתוך הסרט (מהיר)... לחץ שוב על רענון עוד רגע.",
    sync_running_audio = "מסנכרן לקול... לחץ שוב על רענון אחר כך.",
    sync_done = "סונכרן לפי %s ונטען: %s",
    sync_audio = "הקול", sync_track = "רצועת כתוביות",
    tr_partial = "הדקות הקרובות תורגמו ונטענו. השאר ממשיך (%s). לחץ על רענון אחר כך.",
    sync_failed = "הסנכרון נכשל: %s",
    update = "גרסה חדשה %s מוכנה%s. הרץ את install.ps1 כדי לעדכן.",
    update_in = " ב-%s",
    folder = "כל התיקייה", speed_a = "מהירות 25 -> 23.976", speed_b = "מהירות 23.976 -> 25",
    style = "סגנון כתוביות קריא",
    embedded_have = "בסרט כבר יש כתובית ב%s: תפריט Subtitle > רצועה %s.",
    embedded_auto = "אוטומטי: בסרט כבר יש כתובית ב%s (רצועה %s). לא הורדתי.",
    no_first_lang = "אין כתובית ב%s. אפשר לתרגם את %s [%s]: בחר אותה ולחץ על תרגום.",
    quota = "  %s: נשארו %s הורדות היום.",
    batch_started = "מוריד כתוביות לכל הסרטים בתיקייה, ברקע. לחץ על רענון.",
    batch_starting = "עבודת התיקייה מתחילה... לחץ שוב על רענון בעוד כמה שניות.",
    batch_running = "תיקייה: %s סרטים טופלו... לחץ שוב על רענון אחר כך.",
    batch_done = "התיקייה הסתיימה: %s",
    batch_failed = "עבודת התיקייה נכשלה: %s",
    speed_done = "המהירות תוקנה (%s -> %s fps) ונשמרה.",
    style_on = "הסגנון הקריא פעיל. הוא חל מהסרט הבא שתפתח.",
    style_off = "הסגנון הקריא כבוי. הסגנון של VLC יחזור בסרט הבא.",
    osd_loaded = "כתובית נטענה: %s",
    osd_translated = "התרגום נטען",
    osd_synced = "הכתובית סונכרנה",
  },
}

local VIDEO_EXTS = { mkv = true, mp4 = true, avi = true, mov = true, wmv = true,
                     m4v = true, ts = true, webm = true, flv = true, mpg = true }

local dlg = nil
local w = {}
local results = {}
local req_counter = 0
local ui = "en"
local prefs = { langs = 1, target = 1, auto = false, hidehi = false, ui = 1, style = false, sort = 1,
                mode = 1 }   -- mode 1 = simple window, 2 = advanced window

-- Simple window state (stage 5 of the UX review).
local guessed = { season = "", episode = "" }   -- from the video name; the simple window has no fields
local simple = { cand = {}, pos = 0, pick = nil, ack_uri = nil }

-- "Next step" mark on buttons (Unicode works on VLC buttons: checked live).
local MARK = "\226\150\182  "            -- "▶  "
local STAR = "\226\152\133 "             -- "★ "
-- Buttons that appear only when they are useful (dlg:del_widget works: checked live).
local slots = {}
local slot_set                              -- defined after safe()

-- Sort modes for the result list. The saved choice is an index: add new modes at the end.
local SORTS = { "best", "lang", "name", "newest", "downloads", "source" }
local embedded = {}           -- subtitle tracks inside the open video: { n, lang, text }
local pending_search = nil    -- request id of a search that runs in the background
local pending_confirm = nil   -- { key, path, lang, t } waiting for the second Translate click
local last_download = nil     -- { path, lang } of the last downloaded subtitle
local last_auto_uri = nil
local current_sub = nil       -- path of the subtitle that SubHub loaded last

-- VLC 3.0.24 scans extensions in a restricted Lua environment: globals
-- such as pcall and package are missing at scan time. An error at the top
-- level hides the extension, so the top level only defines tables and functions.

local function T(key, ...)
  local s = (STR[ui] and STR[ui][key]) or STR.en[key] or key
  if select("#", ...) > 0 then return string.format(s, ...) end
  return s
end

local function label_of(item)
  return (ui == "he" and item[3]) or item[1]
end

-- ---------------------------------------------------------------- paths ---

local _is_win = nil
local function is_win()
  if _is_win == nil then
    local d = vlc.config.userdatadir() or ""
    _is_win = (d:match("^%a:[\\/]") ~= nil) or (d:sub(1, 2) == "\\\\")
  end
  return _is_win
end

local function join(...)
  return table.concat({ ... }, is_win() and "\\" or "/")
end

local function ext_dir() return join(vlc.config.userdatadir(), "lua", "extensions", "subhub") end
local function data_dir() return join(ext_dir(), "data") end
local function queue_dir() return join(data_dir(), "queue") end
local function script_path() return join(ext_dir(), "subhub.py") end
local function status_file() return join(data_dir(), "translate_status.txt") end
local function sync_file() return join(data_dir(), "sync_status.txt") end
local function batch_file() return join(data_dir(), "batch_status.txt") end
local function prefs_path() return join(data_dir(), "prefs.txt") end

local function file_exists(path)
  local f = io.open(path, "rb")
  if f then f:close() return true end
  return false
end

local function trim(s)
  return ((s or ""):gsub("^%s+", ""):gsub("%s+$", ""))
end

local function basename(path)
  return (path or ""):match("[^\\/]+$") or path or ""
end

-- The installer writes the full python.exe path to python_path.txt.
local function python_cmd()
  local f = io.open(join(ext_dir(), "python_path.txt"), "rb")
  if f then
    local p = trim(f:read("*l"))
    f:close()
    -- SECURITY: refuse shell metacharacters in the configured path.
    if p ~= "" and not p:find('[%"&|<>^%%`$;]') then
      return p
    end
  end
  return is_win() and "python" or "python3"
end

local function quote(s)
  if is_win() then
    return '"' .. s .. '"'   -- Windows paths cannot contain a quote
  end
  return "'" .. s:gsub("'", "'\\''") .. "'"
end

local function ensure_dirs()
  if vlc.io and vlc.io.mkdir then
    vlc.io.mkdir(data_dir(), "0700")    -- returns an error code if it exists
    vlc.io.mkdir(queue_dir(), "0700")
  end
end

-- Wait ms milliseconds. In VLC 3.0.24 on Windows vlc.misc.mdate/mwait are
-- not available to this extension (seen 2026-11-21: answers of the helper
-- stayed in data\queue, the wait ended at once). So fall back to os.clock
-- (on Windows it counts real time) and wait in a short loop. The VLC window
-- waits anyway while a button callback runs.
local function now_ms()
  if vlc.misc and vlc.misc.mdate then return vlc.misc.mdate() / 1000 end
  if os.clock then return os.clock() * 1000 end
  return os.time() * 1000
end

local function sleep_ms(ms)
  local target = now_ms() + ms
  if vlc.misc and vlc.misc.mwait and vlc.misc.mdate then
    vlc.misc.mwait(vlc.misc.mdate() + ms * 1000)
  end
  while now_ms() < target do end
  return true
end

-- ------------------------------------------------------------ JSON/text ---

local function json_str(s)
  s = tostring(s or "")
  s = s:gsub('[%c"\\]', function(c)
    local map = { ['"'] = '\\"', ['\\'] = '\\\\', ['\n'] = '\\n', ['\r'] = '\\r', ['\t'] = '\\t' }
    return map[c] or string.format("\\u%04x", c:byte())
  end)
  return '"' .. s .. '"'
end

local function json_obj(tbl)
  local parts = {}
  for k, v in pairs(tbl) do
    local val
    if type(v) == "table" then
      local items = {}
      for _, x in ipairs(v) do items[#items + 1] = json_str(x) end
      val = "[" .. table.concat(items, ",") .. "]"
    else
      val = json_str(v)
    end
    parts[#parts + 1] = json_str(k) .. ":" .. val
  end
  return "{" .. table.concat(parts, ",") .. "}"
end

local function split_lines(text)
  local lines = {}
  for line in (text or ""):gmatch("[^\n]+") do
    lines[#lines + 1] = line:gsub("\r$", "")
  end
  return lines
end

local function split_tabs(line)
  local out = {}
  for field in (line .. "\t"):gmatch("([^\t]*)\t") do out[#out + 1] = field end
  return out
end

local function to_records(text)
  local records = {}
  for _, line in ipairs(split_lines(text)) do records[#records + 1] = split_tabs(line) end
  return records
end

-- ------------------------------------------------- launching Python ---

-- SubHub.exe from the installer (no Python needed): subhub\bin\SubHub.exe.
-- Without it, SubHub runs the .py files with the installed Python.
local function app_exe()
  if not is_win() then return nil end
  local p = join(ext_dir(), "bin", "SubHub.exe")
  if file_exists(p) then return p end
  return nil
end

-- Start a Python script (or SubHub.exe in the same mode) without waiting.
local function launch_detached(script, extra)
  local exe = app_exe()
  if exe then
    local args = extra or ""
    if script:match("subhub_settings%.py$") then args = " --settings" end
    os.execute('start "" ' .. quote(exe) .. args)
    return
  end
  local py = python_cmd()
  local args = quote(script) .. (extra or "")
  if is_win() then
    local pyw = py:gsub("python%.exe$", "pythonw.exe")
    if pyw ~= py and file_exists(pyw) then py = pyw end
    os.execute('start "" /MIN ' .. quote(py) .. " " .. args)
  else
    os.execute(quote(py) .. " " .. args .. " >/dev/null 2>&1 &")
  end
end

-- Old way (fallback): one process per request, with a console window.
local function run_popen(tbl)
  -- SubHub.exe has no console output: it answers only through the queue.
  if app_exe() and not file_exists(script_path()) then return nil, T("no_helper") end
  tbl.work_dir = data_dir()
  req_counter = req_counter + 1
  local path = join(data_dir(), string.format("req_%d_%d.json", os.time(), req_counter))
  local f, err = io.open(path, "wb")
  if not f then return nil, "Cannot write the request file (" .. tostring(err) .. ")" end
  f:write(json_obj(tbl))
  f:close()
  local cmd = quote(python_cmd()) .. " " .. quote(script_path()) .. " --request " .. quote(path)
  if is_win() then cmd = '"' .. cmd .. ' 2>NUL"' else cmd = cmd .. " 2>/dev/null" end
  local p = io.popen(cmd, "r")
  if not p then return nil, "Cannot start Python" end
  local out = p:read("*a")
  p:close()
  local records = to_records(out)
  if #records == 0 then return nil, "Python gave no answer. Check that Python 3 is installed." end
  return records
end

-- The background helper writes data\helper.alive every 0.2 s.
local function helper_alive()
  local f = io.open(join(data_dir(), "helper.alive"), "rb")
  if not f then return false end
  local line = f:read("*l") or ""
  f:close()
  local ts = tonumber(line:match("\t(%d+)")) or 0
  return os.difftime(os.time(), ts) < 10
end

local helper_failed = false

local function ensure_helper()
  if helper_alive() then return true end
  if helper_failed or not (app_exe() or file_exists(script_path())) then return false end
  if not sleep_ms(1) then return false end      -- no way to wait: use run_popen
  -- Resident: the helper stays after this start, so VLC does not start it again
  -- (each start from VLC goes through cmd.exe and shows a console for a moment).
  launch_detached(script_path(), " --serve --resident")
  for _ = 1, 60 do                             -- up to 6 seconds
    sleep_ms(100)
    if helper_alive() then return true end
  end
  helper_failed = true
  return false
end

local function submit(tbl)
  tbl.work_dir = data_dir()
  req_counter = req_counter + 1
  local id = string.format("r%d_%d", os.time(), req_counter)
  local tmp = join(queue_dir(), id .. ".tmp")
  local f, err = io.open(tmp, "wb")
  if not f then return nil, "Cannot write the request file (" .. tostring(err) .. ")" end
  f:write(json_obj(tbl))
  f:close()
  if not os.rename(tmp, join(queue_dir(), id .. ".json")) then
    return nil, "Cannot queue the request"
  end
  return id
end

local function poll(id)
  local path = join(queue_dir(), id .. ".out")
  local f = io.open(path, "rb")
  if not f then return nil end
  local text = f:read("*a")
  f:close()
  os.remove(path)
  return to_records(text)
end

local function wait_for(id, seconds)
  -- Count real time, not loops: a loop can take less time than expected.
  local start = os.time()
  repeat
    local r = poll(id)
    if r then return r end
    if not sleep_ms(150) then break end
  until os.difftime(os.time(), start) >= seconds
  return poll(id)
end

-- Run a request and wait for the answer.
local function call(tbl, seconds)
  if ensure_helper() then
    local id, err = submit(tbl)
    if not id then return nil, err end
    local r = wait_for(id, seconds)
    if r then return r end
    return nil, T("no_helper")
  end
  return run_popen(tbl)
end

-- ------------------------------------------------------------------- UI ---

-- Colored status lines (VLC labels show HTML: checked live with the UI test).
-- kind: "ok" green, "err" red, "warn" orange, "busy" blue, nil = normal.
local KINDS = { ok = { "#1a7f37", "\226\156\148 " }, err = { "#b42318", "\226\156\150 " },
                warn = { "#b54708", "\226\154\160 " }, busy = { "#0b5cad", "\226\143\179 " } }
local status_plain, status_kind, loaded_plain, loaded_kind = "", nil, "", nil

local function esc(text)
  return (tostring(text or ""):gsub("&", "&amp;"):gsub("<", "&lt;"):gsub(">", "&gt;"))
end

-- SECURITY: all text is escaped first (release names come from web sites).
-- VLC labels do not wrap long text: a long status line made the window wider
-- than the screen. So SubHub breaks the text into lines itself (at spaces;
-- very long words such as paths are cut), and keeps at most max_lines lines.
local UTF8_CHAR = "[\1-\127\194-\244][\128-\191]*"

local function ulen(s)
  local n = 0
  for _ in s:gmatch(UTF8_CHAR) do n = n + 1 end
  return n
end

local function wrap_lines(text, width, max_lines)
  local lines, cur = {}, ""
  local function push(line)
    lines[#lines + 1] = line
  end
  for word in tostring(text or ""):gmatch("%S+") do
    -- Cut a word that is longer than a line (a path or a long release name).
    while ulen(word) > width do
      local head, n = "", 0
      for ch in word:gmatch(UTF8_CHAR) do
        if n >= width then break end
        head, n = head .. ch, n + 1
      end
      if cur ~= "" then push(cur) cur = "" end
      push(head)
      word = word:sub(#head + 1)
    end
    if cur == "" then
      cur = word
    elseif ulen(cur) + 1 + ulen(word) <= width then
      cur = cur .. " " .. word
    else
      push(cur)
      cur = word
    end
  end
  if cur ~= "" then push(cur) end
  if #lines > max_lines then
    local kept = {}
    for i = 1, max_lines do kept[i] = lines[i] end
    kept[max_lines] = kept[max_lines] .. " \226\128\166"     -- " …"
    lines = kept
  end
  return lines
end

-- Characters per line: the simple window is narrower than the full one.
local function line_width()
  return (prefs.mode == 2) and 90 or 70
end

local function rich(text, kind, bold, max_lines)
  local parts = {}
  for _, line in ipairs(wrap_lines(text, line_width(), max_lines or 3)) do parts[#parts + 1] = esc(line) end
  local body = table.concat(parts, "<br>")
  local k = KINDS[kind]
  if k then
    if bold then body = "<b>" .. body .. "</b>" end
    body = "<span style='color:" .. k[1] .. "'>" .. k[2] .. body .. "</span>"
  end
  if ui == "he" then return "<div dir='rtl'>" .. body .. "</div>" end
  return "<span>" .. body .. "</span>"
end

local function set_status(text, kind)
  status_plain, status_kind = text or "", kind
  if w.status then
    w.status:set_text(rich(status_plain, kind))
    dlg:update()
  end
end

local function status_text() return status_plain end

local function set_loaded(text, kind)
  loaded_plain, loaded_kind = text or "", kind
  if w.loaded then
    w.loaded:set_text(rich(loaded_plain, kind, true, 1))
    dlg:update()
  end
end

-- A short message on the video itself (VLC OSD). Not every VLC build allows it.
local function osd(text)
  if vlc.osd and vlc.osd.message and pcall then
    pcall(vlc.osd.message, text, nil, "top-right", 3000000)
  end
end

local function lang_word(code)
  for _, t in ipairs(TARGETS) do
    if t[2] == code and not t[4] then return label_of(t) end
  end
  return (code or "?"):upper()
end

local function current_uri()
  local item = vlc.input.item()
  if item then return item:uri() or "" end
  return ""
end

local function guess(name)
  local base = name
  local ext = base:match("%.(%w+)$")
  if ext and VIDEO_EXTS[ext:lower()] then base = base:sub(1, -(#ext + 2)) end
  base = base:gsub("[%._]", " ")
  local s, e = base:match("[Ss](%d%d?)%s?[Ee](%d%d?%d?)")
  local title = base
  local cut = base:find("[Ss]%d%d?%s?[Ee]%d")
  if cut then title = base:sub(1, cut - 1) end
  -- Keep the year in the title (for example "the institute 2025"). The helper
  -- uses it to find the right show when two shows have the same name.
  local ys, ye = title:find("[%(%[ ][12][90]%d%d[%)%]]?")
  if ys and ys > 1 then title = title:sub(1, ye) end
  title = trim(title:gsub("%s+", " ")):gsub("[%s%-%(%[]+$", "")
  return title, s and tostring(tonumber(s)) or "", e and tostring(tonumber(e)) or ""
end

local function prefill()
  local item = vlc.input.item()
  if not (item and w.title) then return end
  local title, season, episode = guess(item:name() or "")
  guessed.season, guessed.episode = season, episode
  simple.cand, simple.pos, simple.pick, simple.ack_uri = {}, 0, nil, nil
  if slot_set then slot_set("next", nil) slot_set("translate", nil) end
  w.title:set_text(title)
  if w.season then w.season:set_text(season) end
  if w.episode then w.episode:set_text(episode) end
  if w.imdb then w.imdb:set_text("") end
  set_loaded(T("loaded_none"))
  dlg:update()
end

local function load_subtitle(path)
  if not vlc.input.item() then return false end
  -- VLC 3: add_subtitle takes a file PATH, add_subtitle_mrl takes a URI.
  if vlc.input.add_subtitle_mrl and vlc.strings.make_uri then
    vlc.input.add_subtitle_mrl(vlc.strings.make_uri(path), true)
  else
    vlc.input.add_subtitle(path, true)
  end
  return true
end

-- ---------------------------------------------------------------- prefs ---

local function load_prefs()
  local f = io.open(prefs_path(), "rb")
  if not f then return end
  for line in f:lines() do
    local k, v = line:match("^(%a+)=(%w+)")
    local n = tonumber(v or "")
    if k == "langs" and LANG_SETS[n or 0] then prefs.langs = n
    elseif k == "target" and TARGETS[n or 0] then prefs.target = n
    elseif k == "ui" and UI_LANGS[n or 0] then prefs.ui = n
    elseif k == "sort" and SORTS[n or 0] then prefs.sort = n
    elseif k == "mode" and (n == 1 or n == 2) then prefs.mode = n
    elseif k == "auto" or k == "hidehi" or k == "style" then prefs[k] = (v == "1") end
  end
  f:close()
end

-- Each window has only some of the widgets: read the ones that exist.
local function save_prefs()
  if not dlg then return end
  if w.langs then prefs.langs = w.langs:get_value() or prefs.langs end
  if w.target then prefs.target = w.target:get_value() or prefs.target end
  if w.ui then prefs.ui = w.ui:get_value() or prefs.ui end
  if w.auto then prefs.auto = w.auto:get_checked() and true or false end
  if w.hidehi then prefs.hidehi = w.hidehi:get_checked() and true or false end
  if w.style then prefs.style = w.style:get_checked() and true or false end
  local f = io.open(prefs_path(), "wb")
  if not f then return end
  f:write(string.format("langs=%d\ntarget=%d\nui=%d\nauto=%d\nhidehi=%d\nstyle=%d\nsort=%d\nmode=%d\n",
                        prefs.langs, prefs.target, prefs.ui, prefs.auto and 1 or 0,
                        prefs.hidehi and 1 or 0, prefs.style and 1 or 0, prefs.sort, prefs.mode))
  f:close()
end

-- A VLC dropdown selects its first item: add the saved item first.
local function fill_dropdown(dd, items, first)
  if items[first] then dd:add_value(label_of(items[first]), first) end
  for i, v in ipairs(items) do
    if i ~= first then dd:add_value(label_of(v), i) end
  end
end

-- -------------------------------------------------------------- results ---

local function selected_langs()
  local id = w.langs and w.langs:get_value() or prefs.langs
  return (LANG_SETS[id] or LANG_SETS[1])[2]
end

local function hide_hi()
  if w.hidehi then return w.hidehi:get_checked() end
  return prefs.hidehi
end

local function selected_result()
  if not w.list then return simple.pick end     -- simple window: no list
  local sel = w.list:get_selection()
  for id, _ in pairs(sel or {}) do
    return results[id]
  end
  return nil
end

local function fmt_count(n)
  n = tonumber(n) or 0
  if n >= 1000 then return string.format("%.1fk", n / 1000) end
  return tostring(n)
end

-- "OpenSubtitles | EN | EXACT | HI | 1.2k dl | 2026-11-15 | release"
-- Order of the list for the chosen sort mode. "results" keeps the helper's
-- order (best match first); the list shows a sorted copy.
local function sorted_view()
  local mode = SORTS[prefs.sort] or "best"
  local rank = {}
  for i, l in ipairs(selected_langs()) do rank[l] = i end
  rank.en = rank.en or 50
  local view = {}
  for n, r in ipairs(results) do view[#view + 1] = n end
  local function key(r)
    if mode == "lang" then return { rank[r.lang] or 99, -r.pct }
    elseif mode == "name" then return { -r.score, -r.pct }
    elseif mode == "newest" then return { r.date == "" and 1 or 0, r.date, -r.pct }
    elseif mode == "downloads" then return { -r.downloads, -r.pct }
    elseif mode == "source" then return { r.site:lower(), -r.pct } end
    return { -r.pct }
  end
  table.sort(view, function(a, b)
    local ka, kb = key(results[a]), key(results[b])
    for i = 1, #ka do
      local x, y = ka[i], kb[i]
      if x ~= y then
        if mode == "newest" and i == 2 then return x > y end    -- later date first
        return x < y
      end
    end
    return results[a].order < results[b].order               -- stable
  end)
  return view
end

local function render_results()
  if not w.list then return #results end
  w.list:clear()
  local hide = hide_hi()
  local shown = 0
  for _, n in ipairs(sorted_view()) do
    local r = results[n]
    if not (hide and r.hi) then
      local wanted = false
      for _, l in ipairs(selected_langs()) do if l == r.lang then wanted = true end end
      local parts = { string.format("%3d%%", r.pct), r.site, r.lang == "xx" and "?" or r.lang:upper() }
      if not wanted then parts[#parts + 1] = "TRANSLATE" end
      if r.exact then parts[#parts + 1] = "EXACT"
      elseif r.score <= -100 then parts[#parts + 1] = "OTHER EPISODE" end
      if r.hi then parts[#parts + 1] = "HI" end
      if r.downloads > 0 then parts[#parts + 1] = fmt_count(r.downloads) .. " dl" end
      if r.date ~= "" then parts[#parts + 1] = r.date end
      parts[#parts + 1] = r.release
      w.list:add_value(table.concat(parts, "  |  "), n)
      shown = shown + 1
    end
  end
  return shown
end

-- Read search records. Returns the path of an existing subtitle, or nil.
local function apply_search(records, prefix)
  results = {}
  embedded = {}
  local warnings, errmsg, counts, existing = {}, nil, {}, nil
  for _, f in ipairs(records) do
    if f[1] == "M" then
      embedded[#embedded + 1] = { n = f[2], lang = f[3], text = (f[7] == "1") }
    elseif f[1] == "R" then
      results[#results + 1] = {
        token = f[2], source = f[3], site = trim((f[3] or ""):gsub("%s*%b()", "")),
        lang = f[4] or "", release = f[5] or "", downloads = tonumber(f[6]) or 0,
        date = f[7] or "", hi = (f[8] == "1"), score = tonumber(f[9]) or 0, exact = (f[10] == "1"),
        pct = tonumber(f[11]) or 0, order = #results + 1 }
    elseif f[1] == "C" then
      counts[#counts + 1] = f[2] .. " " .. (f[3] or "0")
    elseif f[1] == "W" then
      warnings[#warnings + 1] = f[2] .. ": " .. (f[3] or "")
    elseif f[1] == "E" then
      existing = f[2]
    elseif f[1] == "ERR" then
      errmsg = f[2]
    end
  end
  local shown = render_results()
  local text
  if #results > 0 then
    text = T("results", #results)
    if shown < #results then text = text .. T("hi_hidden", #results - shown) end
  else
    text = errmsg or T("no_results")
  end
  if #counts > 0 then text = text .. " - " .. table.concat(counts, ", ") end
  text = text .. "."
  if #warnings > 0 then text = text .. T("notes") .. table.concat(warnings, " | ") end
  local first = selected_langs()[1]
  local have_first, inside = false, nil
  for _, r in ipairs(results) do if r.lang == first then have_first = true end end
  for _, e in ipairs(embedded) do
    if e.lang == first then inside = e break end
  end
  if inside then
    text = T("embedded_have", lang_word(first), inside.n) .. "  " .. text
  elseif not have_first and results[1] then
    text = T("no_first_lang", lang_word(first), results[1].site, results[1].lang:upper()) .. "  " .. text
  end
  set_status((prefix or "") .. text, (#results == 0) and "warn" or nil)
  if w.download and w.search then
    -- Move the "next step" mark: after a search with results, Download is next.
    w.search:set_text(T("search"))
    w.download:set_text(#results > 0 and (MARK .. T("download")) or T("download"))
  end
  if existing then
    set_loaded(T("loaded_existing", basename(existing)))
    current_sub = current_sub or existing
  end
  return existing
end

local function search_request()
  local function text(widget, fallback)
    if widget then return trim(widget:get_text()) end
    return fallback or ""
  end
  return {
    action = "search", title = text(w.title), season = text(w.season, guessed.season),
    episode = text(w.episode, guessed.episode), imdb = text(w.imdb),
    languages = selected_langs(), media_uri = current_uri() }
end

-- Blocking search (auto mode). Returns the existing subtitle path, or nil.
local function search_now(prefix)
  set_status((prefix or "") .. T("searching"), "busy")
  local records, err = call(search_request(), 60)
  if not records then
    if w.list then w.list:clear() end
    set_status(err)
    return nil
  end
  return apply_search(records, prefix)
end

-- Manual search: wait up to 4 seconds, then leave it running in the background.
local function on_search()
  if w.style and w.style:get_checked() ~= prefs.style then on_style_apply() end
  save_prefs()
  set_status(T("searching"), "busy")
  if ensure_helper() then
    local id, err = submit(search_request())
    if not id then set_status(err) return end
    local records = wait_for(id, 4)
    if records then
      pending_search = nil
      apply_search(records)
    else
      pending_search = id
      set_status(T("searching_bg"), "busy")
    end
  else
    local records, err = run_popen(search_request())
    if not records then w.list:clear() set_status(err) return end
    apply_search(records)
  end
end

-- Returns path, extra text (frame-rate note, quota) or nil, error.
local function download(r)
  local records, err = call({ action = "download", token = r.token, media_uri = current_uri() }, 120)
  if not records then return nil, err end
  local path, extra = nil, ""
  for _, f in ipairs(records) do
    if f[1] == "OK" then
      path = f[2]
      if f[3] and f[3] ~= "" then extra = extra .. "  (" .. f[3] .. ")" end
    elseif f[1] == "Q" then
      extra = extra .. T("quota", f[2] or "", f[3] or "?")
    elseif f[1] == "ERR" then
      return nil, f[2]
    end
  end
  if path then return path, extra end
  return nil, "Unknown answer from the helper"
end

local function download_and_load(r, prefix)
  prefix = prefix or ""
  set_status(prefix .. T("downloading", r.site), "busy")
  local path, extra = download(r)
  if not path then set_status(prefix .. T("download_failed", tostring(extra)), "err") return nil end
  last_download = { path = path, lang = r.lang }
  current_sub = path
  load_subtitle(path)
  local warn = (extra or ""):find("quality") ~= nil
  -- The file name is enough here (the full path made the line very long).
  set_status(prefix .. T("saved", r.site, r.lang:upper(), r.release, basename(path)) .. (extra or ""), warn and "warn" or "ok")
  set_loaded(T("loaded", r.site, r.lang:upper(), r.release), "ok")
  osd(T("osd_loaded", r.site .. " [" .. r.lang:upper() .. "]"))
  return path
end

-- Features 14 + 6: first lines and quality check, without loading.
local function on_preview()
  local r = selected_result()
  if not r then set_status(T("select_first"), "warn") return end
  set_status(T("previewing", r.site), "busy")
  local records, err = call({ action = "preview", token = r.token, media_uri = current_uri() }, 60)
  if not records then set_status(T("download_failed", tostring(err)), "err") return end
  for _, f in ipairs(records) do
    if f[1] == "PV" then
      local lines = {}
      for i = 4, #f do if f[i] ~= "" then lines[#lines + 1] = f[i] end end
      local warn = (f[3] and f[3] ~= "") and T("preview_warn", f[3]) or T("preview_ok")
      set_status(T("preview", f[2] or "?", warn, table.concat(lines, "  /  ")),
                 (f[3] and f[3] ~= "") and "warn" or "ok")
      return
    elseif f[1] == "ERR" then
      set_status(T("download_failed", f[2] or ""), "err") return
    end
  end
  set_status(T("download_failed", "Unknown answer from the helper"), "err")
end

-- Feature 8: bring back the subtitle that SubHub replaced.
local function on_undo()
  set_status(T("undoing"), "busy")
  local records, err = call({ action = "undo", media_uri = current_uri() }, 30)
  if not records then set_status(tostring(err)) return end
  for _, f in ipairs(records) do
    if f[1] == "OK" and f[2] then
      current_sub = f[2]
      load_subtitle(f[2])
      set_status(T("undo_done", basename(f[2])), "ok")
      set_loaded(T("undo_done", basename(f[2])), "ok")
      osd(T("osd_undo"))
      return
    elseif f[1] == "ERR" then
      set_status(f[2] or "") return
    end
  end
end

local function on_download()
  local r = selected_result()
  if not r then set_status(T("select_first"), "warn") return end
  download_and_load(r)
end

-- ------------------------------------------------------------ auto mode ---

local function best_result()
  local first = selected_langs()[1]
  local hide = hide_hi()
  for _, r in ipairs(results) do
    if r.lang == first and r.source ~= "In the video" and not (hide and r.hi)
       and (r.exact or r.score >= 50 or r.pct >= 75) then return r end
  end
  return nil
end

local function run_auto()
  if not (w.auto and w.auto:get_checked()) then return end
  local uri = current_uri()
  if uri == "" or uri == last_auto_uri then return end
  last_auto_uri = uri
  local existing = search_now(T("auto_prefix"))
  if existing then
    set_status(T("auto_exists", basename(existing)), "ok")
    return
  end
  for _, e in ipairs(embedded) do
    if e.lang == selected_langs()[1] then
      set_status(T("embedded_auto", lang_word(e.lang), e.n), "ok")
      return
    end
  end
  local r = best_result()
  if not r then
    set_status(T("auto_none", selected_langs()[1]:upper()))
    return
  end
  download_and_load(r, T("auto_prefix"))
end

-- ---------------------------------------------------------- translation ---

-- Grocery item 8: where the user watches now, in seconds (VLC 3: "time" is in microseconds).
local early_loaded = nil

local function play_position()
  local inp = vlc.object and vlc.object.input and vlc.object.input()
  if not (inp and pcall) then return 0 end
  local ok, v = pcall(vlc.var.get, inp, "time")
  if ok and type(v) == "number" and v > 0 then return v / 1000000 end
  return 0
end

local function start_translation(path, target)
  -- Lua writes STARTING first. Python replaces it with RUNNING / DONE / ERROR.
  local f = io.open(status_file(), "wb")
  if f then f:write("STARTING\t" .. tostring(os.time()) .. "\n") f:close() end
  local req = { action = "translate", path = path, target = target[2],
                dual = target[4] and "1" or "0", media_uri = current_uri(),
                position = string.format("%.1f", play_position()) }
  early_loaded = nil
  if ensure_helper() then
    local id, err = submit(req)
    if not id then set_status(err) return end
  else
    req.work_dir = data_dir()
    req_counter = req_counter + 1
    local rp = join(data_dir(), string.format("req_%d_%d.json", os.time(), req_counter))
    local rf = io.open(rp, "wb")
    if not rf then set_status("Cannot write the request file") return end
    rf:write(json_obj(req))
    rf:close()
    launch_detached(script_path(), " --request " .. quote(rp))
  end
  pending_confirm = nil
  set_status(T("translating", label_of(target)), "busy")
end

-- First click: estimate the cost. Second click (same subtitle and language): start.
-- With no selection, translate the last downloaded subtitle.
local function on_translate()
  save_prefs()
  local t_id = w.target and w.target:get_value() or prefs.target
  local t = TARGETS[t_id] or TARGETS[1]
  local r = selected_result()
  local key = (r and r.token or (last_download and last_download.path) or "") .. "|" .. tostring(t_id)
  if pending_confirm and pending_confirm.key == key and os.difftime(os.time(), pending_confirm.t) < 120 then
    start_translation(pending_confirm.path, t)
    return
  end
  local path, lang
  if r then
    path = download_and_load(r)
    if not path then return end
    lang = r.lang
  elseif last_download then
    path, lang = last_download.path, last_download.lang
  else
    set_status(T("translate_select"), "warn")
    return
  end
  if lang == t[2] and not t[4] then
    set_status(T("already_lang", label_of(t)), "warn")
    return
  end
  local records, err = call({ action = "estimate", path = path, target = t[2] }, 15)
  if not records then set_status(err) return end
  for _, f in ipairs(records) do
    if f[1] == "ERR" then set_status(T("tr_failed", f[2] or ""), "err") return end
    if f[1] == "EST" then
      if f[5] == "1" then
        set_status(T("cached"), "busy")
        start_translation(path, t)
        return
      end
      pending_confirm = { key = key, path = path, t = os.time() }
      local usd = tonumber(f[4] or "")
      if usd then
        local shown = usd < 0.01 and "0.01-" or string.format("%.2f", usd)
        set_status(T("estimate", tonumber(f[2]) or 0, shown, f[6] or ""), "warn")
      else
        set_status(T("estimate_noprice", tonumber(f[2]) or 0, f[6] or ""), "warn")
      end
      return
    end
  end
  set_status(T("tr_unclear"), "warn")
end

-- Returns a status text, or nil when no translation job exists.
local function check_translation()
  local f = io.open(status_file(), "rb")
  if not f then return nil end
  local line = f:read("*l") or ""
  f:close()
  local s = split_tabs(line:gsub("\r$", ""))
  if s[1] == "STARTING" then
    if os.difftime(os.time(), tonumber(s[2]) or os.time()) > 30 then return T("tr_nostart"), "err" end
    return T("tr_starting"), "busy"
  elseif s[1] == "RUNNING" then
    return T("tr_running", s[2] or ""), "busy"
  elseif s[1] == "PARTIAL" then
    -- The minutes after the current position are ready: show them now.
    if s[2] and s[2] ~= "" and early_loaded ~= s[2] then
      early_loaded = s[2]
      load_subtitle(s[2])
      osd(T("osd_translated"))
    end
    return T("tr_partial", s[3] or ""), "busy"
  elseif s[1] == "DONE" then
    early_loaded = nil
    load_subtitle(s[2])
    current_sub = s[2]
    os.remove(status_file())
    local note = (s[3] and s[3] ~= "") and ("  (" .. s[3] .. ")") or ""
    set_loaded(T("loaded_translation", basename(s[2])), "ok")
    osd(T("osd_translated"))
    return T("tr_done", s[2]) .. note, (note ~= "" and "warn" or "ok")
  elseif s[1] == "ERROR" then
    os.remove(status_file())
    return T("tr_failed", s[2] or ""), "err"
  end
  return T("tr_unclear"), "warn"
end

-- --------------------------------------------------------------- timing ---
-- The +/- buttons change VLC's live subtitle delay (spu-delay, microseconds).
-- "Save timing" writes the delay into the .srt file. If this VLC build does not
-- give spu-delay to extensions, the buttons change the file directly.

local function input_obj()
  if vlc.object and vlc.object.input then return vlc.object.input() end
  return nil
end

local function get_delay()
  local inp = input_obj()
  if not (inp and pcall) then return nil end
  local ok, v = pcall(vlc.var.get, inp, "spu-delay")
  if ok and type(v) == "number" then return v end
  return nil
end

local function set_delay(us)
  local inp = input_obj()
  if not (inp and pcall) then return false end
  return (pcall(vlc.var.set, inp, "spu-delay", us))
end

local function shift_file(ms)
  local records, err = call({ action = "shift", path = current_sub, ms = tostring(ms) }, 15)
  if not records then return false, err end
  for _, f in ipairs(records) do
    if f[1] == "ERR" then return false, f[2] end
    if f[1] == "OK" then return true end
  end
  return false, "Unknown answer from the helper"
end

local function on_shift(seconds)
  if not current_sub then set_status(T("no_sub"), "warn") return end
  local d = get_delay()
  if d and set_delay(d + seconds * 1000000) then
    set_status(T("offset", (d + seconds * 1000000) / 1000000))
    return
  end
  local ok, err = shift_file(math.floor(seconds * 1000))
  if not ok then set_status(T("err", tostring(err)), "err") return end
  load_subtitle(current_sub)
  set_status(T("shifted", seconds), "ok")
end

local function on_save_timing()
  if not current_sub then set_status(T("no_sub"), "warn") return end
  local d = get_delay() or 0
  if d == 0 then set_status(T("timing_zero")) return end
  local ok, err = shift_file(math.floor(d / 1000))
  if not ok then set_status(T("err", tostring(err)), "err") return end
  set_delay(0)
  load_subtitle(current_sub)
  set_status(T("timing_saved", d / 1000000), "ok")
end

local function on_sync()
  if not current_sub then set_status(T("no_sub"), "warn") return end
  local f = io.open(sync_file(), "wb")
  if f then f:write("STARTING\t" .. tostring(os.time()) .. "\n") f:close() end
  local req = { action = "sync", path = current_sub, media_uri = current_uri() }
  if ensure_helper() then
    local id, err = submit(req)
    if not id then set_status(err) return end
  else
    req.work_dir = data_dir()
    req_counter = req_counter + 1
    local rp = join(data_dir(), string.format("req_%d_%d.json", os.time(), req_counter))
    local rf = io.open(rp, "wb")
    if not rf then set_status("Cannot write the request file") return end
    rf:write(json_obj(req))
    rf:close()
    launch_detached(script_path(), " --request " .. quote(rp))
  end
  set_status(T("sync_started"), "busy")
end

local function check_sync()
  local f = io.open(sync_file(), "rb")
  if not f then return nil end
  local line = f:read("*l") or ""
  f:close()
  local s = split_tabs(line:gsub("\r$", ""))
  if s[1] == "STARTING" then
    if os.difftime(os.time(), tonumber(s[2]) or os.time()) > 30 then return T("tr_nostart"), "err" end
    return T("sync_starting"), "busy"
  elseif s[1] == "RUNNING" then
    if s[2] == "subtitle" then return T("sync_running_sub"), "busy" end
    if s[2] == "audio" then return T("sync_running_audio"), "busy" end
    return T("sync_running"), "busy"
  elseif s[1] == "DONE" then
    os.remove(sync_file())
    set_delay(0)
    load_subtitle(s[2])
    current_sub = s[2]
    osd(T("osd_synced"))
    -- s[3]: "audio" or "subtitle track N (en)" (grocery item 9)
    local how = s[3] or ""
    if how == "" or how == "audio" then how = T("sync_audio")
    else how = how:gsub("^subtitle track", T("sync_track")) end
    return T("sync_done", how, basename(s[2])), "ok"
  elseif s[1] == "ERROR" then
    os.remove(sync_file())
    return T("sync_failed", s[2] or ""), "err"
  end
  return nil
end

-- ---------------------------------------------------------- folder job ---

local function on_folder()
  save_prefs()
  if current_uri():sub(1, 5) ~= "file:" then set_status(T("no_sub"), "warn") return end
  local f = io.open(batch_file(), "wb")
  if f then f:write("STARTING\t" .. tostring(os.time()) .. "\n") f:close() end
  local req = { action = "batch", media_uri = current_uri(), languages = selected_langs() }
  if ensure_helper() then
    local id, err = submit(req)
    if not id then set_status(err) return end
  else
    req.work_dir = data_dir()
    req_counter = req_counter + 1
    local rp = join(data_dir(), string.format("req_%d_%d.json", os.time(), req_counter))
    local rf = io.open(rp, "wb")
    if not rf then set_status("Cannot write the request file") return end
    rf:write(json_obj(req))
    rf:close()
    launch_detached(script_path(), " --request " .. quote(rp))
  end
  set_status(T("batch_started"), "busy")
end

local function check_batch()
  local f = io.open(batch_file(), "rb")
  if not f then return nil end
  local line = f:read("*l") or ""
  f:close()
  local s = split_tabs(line:gsub("\r$", ""))
  if s[1] == "STARTING" then
    if os.difftime(os.time(), tonumber(s[2]) or os.time()) > 30 then return T("tr_nostart"), "err" end
    return T("batch_starting"), "busy"
  elseif s[1] == "RUNNING" then
    return T("batch_running", s[2] or ""), "busy"
  elseif s[1] == "DONE" then
    os.remove(batch_file())
    osd(T("batch_done", s[3] or ""))
    return T("batch_done", s[3] or ""), "ok"
  elseif s[1] == "ERROR" then
    os.remove(batch_file())
    return T("batch_failed", s[2] or ""), "err"
  end
  return nil
end

-- ------------------------------------------------------- speed and style ---

local function on_speed(from_fps, to_fps)
  if not current_sub then set_status(T("no_sub"), "warn") return end
  local records, err = call({ action = "scale", path = current_sub, from_fps = from_fps, to_fps = to_fps }, 15)
  if not records then set_status(T("err", tostring(err)), "err") return end
  for _, f in ipairs(records) do
    if f[1] == "ERR" then set_status(T("err", f[2] or ""), "err") return end
  end
  load_subtitle(current_sub)
  set_status(T("speed_done", from_fps, to_fps), "ok")
end

-- Readable style: bigger text, an outline and a dark box behind the text, in a
-- font with good Hebrew letters. VLC applies it to the next video it opens.
local STYLE = {
  { "freetype-font", "Arial" },
  { "freetype-rel-fontsize", 12 },
  { "freetype-outline-thickness", 4 },
  { "freetype-background-opacity", 160 },
  { "freetype-background-color", 0 },
}

local function apply_style(on)
  if not (vlc.config and vlc.config.set and pcall) then return false end
  for _, kv in ipairs(STYLE) do
    if on then
      pcall(vlc.config.set, kv[1], kv[2])
    end
  end
  if not on then
    -- VLC's defaults
    pcall(vlc.config.set, "freetype-rel-fontsize", 0)
    pcall(vlc.config.set, "freetype-outline-thickness", 4)
    pcall(vlc.config.set, "freetype-background-opacity", 0)
  end
  return true
end

local function on_style_apply()
  local on = w.style:get_checked()
  apply_style(on)
  save_prefs()
  set_status(on and T("style_on") or T("style_off"))
end

-- Refresh: show finished search results and load a finished translation.
local function sort_label()
  return T("sort", T("sort_" .. (SORTS[prefs.sort] or "best")))
end

-- VLC has no "changed" event for a dropdown, so the sort is a button: each click
-- moves to the next mode and sorts the list at once.
local function on_sort()
  prefs.sort = (prefs.sort or 1) % #SORTS + 1
  if w.sort then w.sort:set_text(sort_label()) end
  save_prefs()
  if #results > 0 then render_results() end
  set_status(T("sorted_by", T("sort_" .. SORTS[prefs.sort])))
end

local function on_refresh()
  local texts = {}
  if pending_search then
    local records = poll(pending_search)
    if records then
      pending_search = nil
      apply_search(records)
      texts[#texts + 1] = status_text()
    else
      texts[#texts + 1] = T("searching_bg")
    end
  end
  local kinds = {}
  local tr, k1 = check_translation()
  if tr then texts[#texts + 1] = tr kinds[#kinds + 1] = k1 end
  local sy, k2 = check_sync()
  if sy then texts[#texts + 1] = sy kinds[#kinds + 1] = k2 end
  local bt, k3 = check_batch()
  if bt then texts[#texts + 1] = bt kinds[#kinds + 1] = k3 end
  if w.style and w.style:get_checked() ~= prefs.style then
    on_style_apply()
    texts[#texts + 1] = status_text()
  end
  if #texts == 0 then texts[1] = T("nothing_pending") end
  local kind = nil
  for _, want in ipairs({ "err", "warn", "ok", "busy" }) do
    for _, k in ipairs(kinds) do if k == want and not kind then kind = want end end
  end
  set_status(table.concat(texts, "   "), kind)
end

local function on_settings()
  local settings = join(ext_dir(), "subhub_settings.py")
  if not (app_exe() or file_exists(settings)) then set_status(T("no_settings"), "err") return end
  launch_detached(settings, "")
  set_status(T("settings_open"))
end

-- ------------------------------------------------- simple window (stage 5) ---

-- Results in a wanted language, best first (the helper sorts by percent).
-- Tracks inside the video are left out: VLC can show them without a download.
local function simple_candidates()
  local langs, hide, out = selected_langs(), hide_hi(), {}
  for _, r in ipairs(results) do
    local wanted = false
    for _, l in ipairs(langs) do if l == r.lang then wanted = true end end
    if wanted and r.source ~= "In the video" and not (hide and r.hi) then out[#out + 1] = r end
  end
  return out
end

local on_next                               -- defined below

local function load_candidate(pos)
  local r = simple.cand[pos]
  simple.pos, simple.pick = pos, r
  if download_and_load(r) then
    local key = (pos < #simple.cand) and "simple_loaded" or "simple_loaded_last"
    set_status(T(key, status_text(), pos, #simple.cand), status_kind)
    if pos < #simple.cand then slot_set("next", T("next_btn"), on_next) else slot_set("next", nil) end
    local t = TARGETS[prefs.target] or TARGETS[1]
    if r.lang ~= t[2] or t[4] then
      slot_set("translate", T("translate_to", label_of(t)), on_translate)
    else
      slot_set("translate", nil)
    end
  end
end

local function on_find_load()
  save_prefs()
  local uri = current_uri()
  local existing = search_now()
  local first = selected_langs()[1]
  if simple.ack_uri ~= uri then
    -- Do not replace what is already there without a second click.
    if existing then
      simple.ack_uri = uri
      set_status(T("simple_exists"), "warn")
      return
    end
    for _, e in ipairs(embedded) do
      if e.lang == first then
        simple.ack_uri = uri
        set_status(T("simple_inside", lang_word(first), e.n), "warn")
        return
      end
    end
  end
  simple.cand = simple_candidates()
  if #simple.cand == 0 then
    simple.pick = nil
    for _, r in ipairs(results) do
      if r.source ~= "In the video" and not (hide_hi() and r.hi) then simple.pick = r break end
    end
    slot_set("next", nil)
    if simple.pick then
      local t = TARGETS[prefs.target] or TARGETS[1]
      set_status(T("simple_no_lang", lang_word(first), simple.pick.lang:upper(), simple.pick.site, label_of(t)), "warn")
      slot_set("translate", STAR .. T("translate_to", label_of(t)), on_translate)
    else
      set_status(T("simple_none"), "warn")
    end
    return
  end
  load_candidate(1)
end

on_next = function()
  if #simple.cand == 0 then set_status(T("simple_ready")) return end
  if simple.pos >= #simple.cand then set_status(T("simple_no_next"), "warn") return end
  load_candidate(simple.pos + 1)
end

local function on_close()
  vlc.deactivate()
end

-- pcall is missing while VLC scans the file, but exists when a button runs.
local function safe(fn)
  return function()
    if pcall then
      local ok, err = pcall(fn)
      if not ok then
        set_status(T("err", tostring(err)), "err")
        vlc.msg.err("subhub: " .. tostring(err))
      end
    else
      fn()
    end
  end
end

-- Show a button in a slot (label + callback) or hide it (label = nil).
-- Without del_widget (older VLC), the simple window keeps all buttons.
slot_set = function(name, label, cb)
  local sl = slots[name]
  if not (sl and dlg and dlg.del_widget) then return end
  if sl.label == label then return end
  if sl.widget then dlg:del_widget(sl.widget) end
  if label then
    sl.widget = dlg:add_button(label, safe(cb), sl.col, sl.row, 1, 1)
  else
    sl.widget = dlg:add_label("", sl.col, sl.row, 1, 1)
  end
  sl.label = label
  dlg:update()
end

local switch_mode

-- Simple window: 5 controls for the main task (UX review, stage 5, F-02/F-03/F-07).
local function build_simple()
  dlg:add_label(T("title"), 1, 1, 1, 1)
  w.title = dlg:add_text_input("", 2, 1, 3, 1)
  dlg:add_button(MARK .. T("find_btn"), safe(on_find_load), 1, 2, 1, 1)
  local t = TARGETS[prefs.target] or TARGETS[1]
  slots = {}
  if dlg.del_widget then
    -- Next and Translate appear when they are useful.
    slots.next = { col = 2, row = 2, widget = dlg:add_label("", 2, 2, 1, 1) }
    slots.translate = { col = 3, row = 2, widget = dlg:add_label("", 3, 2, 1, 1) }
  else
    dlg:add_button(T("next_btn"), safe(on_next), 2, 2, 1, 1)
    dlg:add_button(T("translate_to", label_of(t)), safe(on_translate), 3, 2, 1, 1)
  end
  dlg:add_button(T("more_btn"), safe(function() switch_mode(2) end), 4, 2, 1, 1)
  w.loaded = dlg:add_label(T("loaded_none"), 1, 3, 4, 1)
  w.status = dlg:add_label(T("simple_ready"), 1, 4, 4, 1)
  w.auto = dlg:add_check_box(T("auto"), prefs.auto, 1, 5, 2, 1)
  dlg:add_button(T("refresh"), safe(on_refresh), 3, 5, 1, 1)
  dlg:add_button(T("close"), on_close, 4, 5, 1, 1)
end

local function build_advanced()
  dlg:add_label(T("title"), 1, 1, 1, 1)
  w.title = dlg:add_text_input("", 2, 1, 3, 1)
  dlg:add_label(T("season"), 1, 2, 1, 1)
  w.season = dlg:add_text_input("", 2, 2, 1, 1)
  dlg:add_label(T("episode"), 3, 2, 1, 1)
  w.episode = dlg:add_text_input("", 4, 2, 1, 1)
  dlg:add_label(T("languages"), 1, 3, 1, 1)
  w.langs = dlg:add_dropdown(2, 3, 1, 1)
  fill_dropdown(w.langs, LANG_SETS, prefs.langs)
  dlg:add_label(T("imdb"), 3, 3, 1, 1)
  w.imdb = dlg:add_text_input("", 4, 3, 1, 1)
  w.search = dlg:add_button(MARK .. T("search"), safe(on_search), 1, 4, 1, 1)
  w.download = dlg:add_button(T("download"), safe(on_download), 2, 4, 1, 1)
  dlg:add_button(T("translate"), safe(on_translate), 3, 4, 1, 1)
  w.target = dlg:add_dropdown(4, 4, 1, 1)
  fill_dropdown(w.target, TARGETS, prefs.target)
  w.list = dlg:add_list(1, 5, 4, 10)
  w.hidehi = dlg:add_check_box(T("hidehi"), prefs.hidehi, 1, 15, 1, 1)
  w.sort = dlg:add_button(sort_label(), safe(on_sort), 2, 15, 1, 1)
  w.auto = dlg:add_check_box(T("auto"), prefs.auto, 3, 15, 2, 1)
  w.loaded = dlg:add_label(T("loaded_none"), 1, 16, 4, 1)
  w.status = dlg:add_label(T("ready"), 1, 17, 4, 1)
  dlg:add_button(T("refresh"), safe(on_refresh), 1, 18, 1, 1)
  dlg:add_button(T("settings"), safe(on_settings), 2, 18, 1, 1)
  w.ui = dlg:add_dropdown(3, 18, 1, 1)
  fill_dropdown(w.ui, UI_LANGS, prefs.ui)
  dlg:add_button(T("close"), on_close, 4, 18, 1, 1)
  dlg:add_button(T("sync"), safe(on_sync), 1, 19, 1, 1)
  dlg:add_button(T("minus"), safe(function() on_shift(-0.5) end), 2, 19, 1, 1)
  dlg:add_button(T("plus"), safe(function() on_shift(0.5) end), 3, 19, 1, 1)
  dlg:add_button(T("savetiming"), safe(on_save_timing), 4, 19, 1, 1)
  dlg:add_button(T("folder"), safe(on_folder), 1, 20, 1, 1)
  dlg:add_button(T("speed_a"), safe(function() on_speed("25", "23.976") end), 2, 20, 1, 1)
  dlg:add_button(T("speed_b"), safe(function() on_speed("23.976", "25") end), 3, 20, 1, 1)
  w.style = dlg:add_check_box(T("style"), prefs.style, 4, 20, 1, 1)
  dlg:add_button(T("preview_btn"), safe(on_preview), 1, 21, 1, 1)
  dlg:add_button(T("undo_btn"), safe(on_undo), 2, 21, 1, 1)
  dlg:add_button(T("simple_btn"), safe(function() switch_mode(1) end), 3, 21, 1, 1)
end


local function show_dialog(keep)
  load_prefs()
  ui = (UI_LANGS[prefs.ui] or UI_LANGS[1])[2]
  dlg = vlc.dialog("SubHub " .. VERSION .. " - subtitle search")
  if prefs.mode == 2 then build_advanced() else build_simple() end
  dlg:show()
  if not keep then prefill() end
end

-- Rebuild the window in the other mode. VLC cannot hide a widget, so the
-- window is made again; the title, status and results stay.
switch_mode = function(mode)
  local title = w.title and w.title:get_text() or ""
  local status, skind = status_plain, status_kind
  local loaded, lkind = loaded_plain, loaded_kind
  save_prefs()
  prefs.mode = mode
  save_prefs()
  dlg:delete()
  dlg, w = nil, {}
  show_dialog(true)
  w.title:set_text(title)
  set_status(status, skind)
  set_loaded(loaded, lkind)
  render_results()
  if w.download and w.search and #results > 0 then
    w.search:set_text(T("search"))
    w.download:set_text(MARK .. T("download"))
  end
  dlg:update()
end

-- ------------------------------------------------------- VLC callbacks ---

function descriptor()
  return {
    title = "SubHub - subtitle search",
    version = VERSION,
    author = "RDP",
    shortdesc = "SubHub subtitles",
    description = "Search subtitles in OpenSubtitles, SubDL, Wizdom, Ktuvit and "
               .. "SubtitleCat. Download, load and translate them.",
    capabilities = { "input-listener" },
  }
end

-- Report which functions this VLC build gives to extensions at run time.
local function missing_functions()
  local missing = {}
  if not (io and io.popen) then missing[#missing + 1] = "io.popen" end
  if not (io and io.open) then missing[#missing + 1] = "io.open" end
  if not (os and os.execute) then missing[#missing + 1] = "os.execute" end
  if not (os and os.remove and os.rename) then missing[#missing + 1] = "os.remove/os.rename" end
  return missing
end

function activate()
  ensure_dirs()
  show_dialog()
  local missing = missing_functions()
  if #missing > 0 then
    set_status(T("blocked", table.concat(missing, ", ")), "err")
    vlc.msg.warn("subhub: missing functions: " .. table.concat(missing, ", "))
    return
  end
  if prefs.style then safe(function() apply_style(true) end)() end
  safe(ensure_helper)()     -- start the background helper once
  safe(run_auto)()
  safe(function()
    local records = call({ action = "update_check" }, 3)
    for _, f in ipairs(records or {}) do
      if f[1] == "UPD" then
        local where = (f[3] and f[3] ~= "") and T("update_in", f[3]) or ""
        set_status(status_text() .. "   " .. T("update", f[2] or "?", where))
      end
    end
  end)()
end

function deactivate()
  if dlg then
    if w.style and w.style:get_checked() ~= prefs.style then safe(on_style_apply)() end
    safe(save_prefs)()
    if w.ui and w.ui:get_value() ~= nil then
      local chosen = (UI_LANGS[w.ui:get_value()] or UI_LANGS[1])[2]
      if chosen ~= ui then vlc.msg.info("subhub: " .. T("ui_next")) end
    end
    dlg:delete()
  end
  dlg, w, results = nil, {}, {}
  last_auto_uri, pending_search, pending_confirm, current_sub = nil, nil, nil, nil
end

function close()
  vlc.deactivate()
end

function input_changed()
  if dlg then
    safe(prefill)()
    safe(run_auto)()   -- only when the Auto box is checked and the video changed
  end
end

function meta_changed()
end
