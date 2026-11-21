--[[
 SubHub - subtitle search for VLC 3.x
 Searches OpenSubtitles, SubDL, Wizdom, Ktuvit and SubtitleCat,
 downloads a subtitle, loads it into the player, and can translate it
 in the background with the Claude API.

 Install: run install.ps1 (Windows). It copies this file to
   %APPDATA%\vlc\lua\extensions\subhub.lua
 and the helper to
   %APPDATA%\vlc\lua\extensions\subhub\subhub.py

 Use: VLC menu View > SubHub - subtitle search.

 SECURITY:
 - This file holds no secrets. API keys are read by the Python helper
   from environment variables or from subhub\.env.
 - User text (title, IMDb id) goes into a JSON request file, never into
   the command line. The command line has only fixed paths. This
   prevents command injection.
--]]

local VERSION = "0.4.0"

local LANG_SETS = {
  { "Hebrew + English", { "he", "en" } },
  { "Hebrew",           { "he" } },
  { "English",          { "en" } },
  { "English + Hebrew", { "en", "he" } },
  { "Arabic",           { "ar" } },
  { "Russian",          { "ru" } },
  { "French",           { "fr" } },
  { "Spanish",          { "es" } },
}

local TARGETS = {
  { "Hebrew", "he" }, { "English", "en" }, { "Arabic", "ar" }, { "Russian", "ru" },
  { "French", "fr" }, { "Spanish", "es" }, { "German", "de" },
}

local VIDEO_EXTS = { mkv = true, mp4 = true, avi = true, mov = true, wmv = true,
                     m4v = true, ts = true, webm = true, flv = true, mpg = true }

local dlg = nil
local w = {}
local results = {}
local req_counter = 0

-- ---------------------------------------------------------------- paths ---

-- VLC 3.0.24 scans extensions in a restricted Lua environment: globals
-- such as pcall and package are missing at scan time. An error at the top
-- level hides the extension, so the top level only defines functions.
-- Windows is detected at run time from the VLC user data path.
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

local function ext_dir()
  return join(vlc.config.userdatadir(), "lua", "extensions", "subhub")
end

local function data_dir()
  return join(ext_dir(), "data")
end

local function script_path()
  return join(ext_dir(), "subhub.py")
end

local function file_exists(path)
  local f = io.open(path, "rb")
  if f then f:close() return true end
  return false
end

local function trim(s)
  return ((s or ""):gsub("^%s+", ""):gsub("%s+$", ""))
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
    vlc.io.mkdir(data_dir(), "0700")  -- returns an error code if it exists
  end
end

-- ------------------------------------------------------- request / run ---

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

local function write_request(tbl)
  tbl.work_dir = data_dir()
  req_counter = req_counter + 1
  local stamp = (os and os.time) and os.time() or 0
  local name = string.format("req_%d_%d.json", stamp, req_counter)
  local path = join(data_dir(), name)
  local f, err = io.open(path, "wb")
  if not f then
    return nil, "Cannot write the request file (" .. tostring(err) .. "). Run install.ps1 again."
  end
  f:write(json_obj(tbl))
  f:close()
  return path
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

-- Run the helper and wait. Returns a list of tab-separated records.
local function run_sync(req_path)
  if not file_exists(script_path()) then
    return nil, "subhub.py was not found. Run install.ps1 again."
  end
  local cmd = quote(python_cmd()) .. " " .. quote(script_path()) .. " --request " .. quote(req_path)
  if is_win() then
    cmd = '"' .. cmd .. ' 2>NUL"'   -- extra quotes: cmd.exe removes the outer pair
  else
    cmd = cmd .. " 2>/dev/null"
  end
  local p = io.popen(cmd, "r")
  if not p then return nil, "Cannot start Python" end
  local out = p:read("*a")
  p:close()
  local records = {}
  for _, line in ipairs(split_lines(out)) do
    records[#records + 1] = split_tabs(line)
  end
  if #records == 0 then
    return nil, "Python gave no answer. Check that Python 3 is installed (see README)."
  end
  return records
end

-- Start a Python script without waiting (translation job, Settings window).
local function launch_detached(script, extra)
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

local function run_background(req_path)
  launch_detached(script_path(), " --request " .. quote(req_path))
end

-- ------------------------------------------------------------------- UI ---

local function set_status(text)
  if w.status then
    w.status:set_text(text)
    dlg:update()
  end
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
  w.title:set_text(title)
  w.season:set_text(season)
  w.episode:set_text(episode)
  w.imdb:set_text("")
  dlg:update()
end

local function selected_result()
  local sel = w.list:get_selection()
  for id, _ in pairs(sel or {}) do
    return results[id]
  end
  return nil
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

local function download(r)
  local req, err = write_request({ action = "download", token = r.token, media_uri = current_uri() })
  if not req then return nil, err end
  local records, rerr = run_sync(req)
  if not records then return nil, rerr end
  for _, f in ipairs(records) do
    if f[1] == "OK" then return f[2] end
    if f[1] == "ERR" then return nil, f[2] end
  end
  return nil, "Unknown answer from the helper"
end

-- ------------------------------------------------------------- actions ---

-- ---------------------------------------------------------------- prefs ---
-- Remembered choices, in data\prefs.txt (no secrets).

local prefs = { langs = 1, target = 1, auto = false, hidehi = false }

local function prefs_path()
  return join(data_dir(), "prefs.txt")
end

local function load_prefs()
  local f = io.open(prefs_path(), "rb")
  if not f then return end
  for line in f:lines() do
    local k, v = line:match("^(%a+)=(%w+)")
    if k == "langs" and LANG_SETS[tonumber(v) or 0] then prefs.langs = tonumber(v)
    elseif k == "target" and TARGETS[tonumber(v) or 0] then prefs.target = tonumber(v)
    elseif k == "auto" or k == "hidehi" then prefs[k] = (v == "1") end
  end
  f:close()
end

local function save_prefs()
  if not (w.langs and w.target and w.auto and w.hidehi) then return end
  prefs.langs = w.langs:get_value() or prefs.langs
  prefs.target = w.target:get_value() or prefs.target
  prefs.auto = w.auto:get_checked() and true or false
  prefs.hidehi = w.hidehi:get_checked() and true or false
  local f = io.open(prefs_path(), "wb")
  if not f then return end
  f:write(string.format("langs=%d\ntarget=%d\nauto=%d\nhidehi=%d\n", prefs.langs, prefs.target,
                        prefs.auto and 1 or 0, prefs.hidehi and 1 or 0))
  f:close()
end

-- Add the saved item first: a VLC dropdown selects its first item.
local function fill_dropdown(dd, items, first)
  if items[first] then dd:add_value(items[first][1], first) end
  for i, v in ipairs(items) do
    if i ~= first then dd:add_value(v[1], i) end
  end
end

-- -------------------------------------------------------------- results ---

local function selected_langs()
  return (LANG_SETS[w.langs:get_value()] or LANG_SETS[1])[2]
end

local function fmt_count(n)
  n = tonumber(n) or 0
  if n >= 1000 then return string.format("%.1fk", n / 1000) end
  return tostring(n)
end

-- "OpenSubtitles | EN | EXACT | HI | 1.2k dl | 2026-11-15 | release"
local function render_results()
  w.list:clear()
  local hide = w.hidehi:get_checked()
  local shown = 0
  for n, r in ipairs(results) do
    if not (hide and r.hi) then
      local parts = { r.site, r.lang:upper() }
      if r.exact then parts[#parts + 1] = "EXACT"
      elseif r.score >= 50 then parts[#parts + 1] = "BEST"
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

-- Run a search. Returns the path of an existing subtitle for this video, or nil.
local function do_search(prefix)
  prefix = prefix or ""
  set_status(prefix .. "Searching all sources... VLC does not respond until the search ends.")
  local req, err = write_request({
    action = "search", title = trim(w.title:get_text()), season = trim(w.season:get_text()),
    episode = trim(w.episode:get_text()), imdb = trim(w.imdb:get_text()), languages = selected_langs(),
    media_uri = current_uri() })
  if not req then set_status(err) return nil end
  local records, rerr = run_sync(req)
  results = {}
  if not records then w.list:clear() set_status(rerr) return nil end
  local warnings, errmsg, counts, existing = {}, nil, {}, nil
  for _, f in ipairs(records) do
    if f[1] == "R" then
      results[#results + 1] = {
        token = f[2], source = f[3], site = trim((f[3] or ""):gsub("%s*%b()", "")),
        lang = f[4] or "", release = f[5] or "", downloads = tonumber(f[6]) or 0,
        date = f[7] or "", hi = (f[8] == "1"), score = tonumber(f[9]) or 0, exact = (f[10] == "1") }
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
    text = string.format("%d results", #results)
    if shown < #results then text = text .. string.format(" (%d HI hidden)", #results - shown) end
  else
    text = errmsg or "No results"
  end
  if #counts > 0 then text = text .. " - " .. table.concat(counts, ", ") end
  text = text .. "."
  if #warnings > 0 then text = text .. "  Notes: " .. table.concat(warnings, " | ") end
  set_status(prefix .. text)
  return existing
end

local function on_search()
  save_prefs()
  do_search()
end

local last_download = nil   -- { path = ..., lang = ... } of the last downloaded subtitle

local function download_and_load(r, prefix)
  prefix = prefix or ""
  set_status(prefix .. "Downloading from " .. r.site .. "...")
  local path, err = download(r)
  if not path then set_status(prefix .. "Download failed: " .. tostring(err)) return nil end
  last_download = { path = path, lang = r.lang }
  load_subtitle(path)
  set_status(prefix .. "Loaded " .. r.site .. " [" .. r.lang:upper() .. "] " .. r.release ..
             "  -> saved as " .. path)
  return path
end

local function on_download()
  local r = selected_result()
  if not r then set_status("Select a result first.") return end
  download_and_load(r)
end

-- Auto mode: search, then download the best match in the first language.
local last_auto_uri = nil

local function best_result()
  local first = selected_langs()[1]
  local hide = w.hidehi:get_checked()
  for _, r in ipairs(results) do
    if r.lang == first and not (hide and r.hi) and (r.exact or r.score >= 50) then return r end
  end
  return nil
end

local function run_auto()
  if not (w.auto and w.auto:get_checked()) then return end
  local uri = current_uri()
  if uri == "" or uri == last_auto_uri then return end
  last_auto_uri = uri
  local existing = do_search("Auto: ")
  if existing then
    set_status("Auto: a subtitle already exists, nothing downloaded (" .. existing .. ").")
    return
  end
  local r = best_result()
  if not r then
    set_status("Auto: no EXACT or BEST match in " .. selected_langs()[1]:upper() ..
               ". Choose a result from the list.")
    return
  end
  download_and_load(r, "Auto: ")
end

local function status_file()
  return join(data_dir(), "translate_status.txt")
end

local function start_translation(path, target)
  -- Lua writes STARTING first. Python replaces it with RUNNING / DONE / ERROR.
  -- If it stays STARTING, Python did not start (see on_check).
  local f = io.open(status_file(), "wb")
  if f then f:write("STARTING\t" .. tostring(os.time()) .. "\n") f:close() end
  local req, rerr = write_request({ action = "translate", path = path, target = target[2],
                                   media_uri = current_uri() })
  if not req then set_status(rerr) return end
  run_background(req)
  set_status("Translating to " .. target[1] .. " in the background (about 1 minute). " ..
             "Then click 'Load translation'.")
end

-- Translate the selected result. With no selection, translate the last
-- downloaded subtitle (the one that is already loaded).
local function on_translate()
  save_prefs()
  local t = TARGETS[w.target:get_value()] or TARGETS[1]
  local r = selected_result()
  local path, lang
  if r then
    set_status("Downloading from " .. r.site .. "...")
    local err
    path, err = download(r)
    if not path then set_status("Download failed: " .. tostring(err)) return end
    lang = r.lang
    last_download = { path = path, lang = lang }
    load_subtitle(path)
  elseif last_download then
    path, lang = last_download.path, last_download.lang
  else
    set_status("Select a result in the list (or download one first), choose a language, then click 'Translate'.")
    return
  end
  if lang == t[2] then
    set_status("This subtitle is already in " .. t[1] .. ". Choose another language.")
    return
  end
  start_translation(path, t)
end

local function on_check()
  local f = io.open(status_file(), "rb")
  if not f then
    set_status("No translation was started. Choose a language and click 'Translate' first.")
    return
  end
  local line = f:read("*l") or ""
  f:close()
  local s = split_tabs(line:gsub("\r$", ""))
  if s[1] == "STARTING" then
    local age = os.time() - (tonumber(s[2]) or os.time())
    if age > 30 then
      set_status("The translation helper did not start. Check Python and subhub\\data\\subhub.log.")
    else
      set_status("The translation is starting... Click again in a few seconds.")
    end
  elseif s[1] == "RUNNING" then
    set_status("Translating... " .. (s[2] or "") .. "  Click again later.")
  elseif s[1] == "DONE" then
    load_subtitle(s[2])
    os.remove(status_file())
    local note = (s[3] and s[3] ~= "") and ("  Note: " .. s[3]) or ""
    set_status("Translation loaded: " .. s[2] .. note)
  elseif s[1] == "ERROR" then
    os.remove(status_file())
    set_status("Translation failed: " .. (s[2] or "unknown error"))
  else
    set_status("The translation status is not clear. Try again.")
  end
end

local function on_settings()
  local settings = join(ext_dir(), "subhub_settings.py")
  if not file_exists(settings) then
    set_status("subhub_settings.py was not found. Run install.ps1 again.")
    return
  end
  launch_detached(settings, "")
  set_status("The Settings window opens in a few seconds. Save there, then search again.")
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
        set_status("Error: " .. tostring(err))
        vlc.msg.err("subhub: " .. tostring(err))
      end
    else
      fn()
    end
  end
end

local function show_dialog()
  load_prefs()
  dlg = vlc.dialog("SubHub " .. VERSION .. " - subtitle search")
  dlg:add_label("Title:", 1, 1, 1, 1)
  w.title = dlg:add_text_input("", 2, 1, 3, 1)
  dlg:add_label("Season:", 1, 2, 1, 1)
  w.season = dlg:add_text_input("", 2, 2, 1, 1)
  dlg:add_label("Episode:", 3, 2, 1, 1)
  w.episode = dlg:add_text_input("", 4, 2, 1, 1)
  dlg:add_label("Languages:", 1, 3, 1, 1)
  w.langs = dlg:add_dropdown(2, 3, 1, 1)
  fill_dropdown(w.langs, LANG_SETS, prefs.langs)
  dlg:add_label("IMDb id (optional):", 3, 3, 1, 1)
  w.imdb = dlg:add_text_input("", 4, 3, 1, 1)
  dlg:add_button("Search", safe(on_search), 1, 4, 1, 1)
  dlg:add_button("Download + load", safe(on_download), 2, 4, 1, 1)
  dlg:add_button("Translate to >>", safe(on_translate), 3, 4, 1, 1)
  w.target = dlg:add_dropdown(4, 4, 1, 1)
  fill_dropdown(w.target, TARGETS, prefs.target)
  w.list = dlg:add_list(1, 5, 4, 10)
  w.hidehi = dlg:add_check_box("Hide HI (hearing impaired) subtitles", prefs.hidehi, 1, 15, 2, 1)
  w.auto = dlg:add_check_box("Auto: search + load the best match when a video opens", prefs.auto, 3, 15, 2, 1)
  w.status = dlg:add_label("Ready. Check the title and click Search.", 1, 16, 4, 1)
  dlg:add_button("Load translation", safe(on_check), 1, 17, 1, 1)
  dlg:add_button("Settings...", safe(on_settings), 2, 17, 1, 1)
  dlg:add_button("Close", on_close, 4, 17, 1, 1)
  dlg:show()
  prefill()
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
  if not (os and os.remove) then missing[#missing + 1] = "os.remove" end
  return missing
end

function activate()
  ensure_dirs()
  show_dialog()
  local missing = missing_functions()
  if #missing > 0 then
    set_status("This VLC build blocks: " .. table.concat(missing, ", ") ..
               ". SubHub cannot run the helper. Send this message to support.")
    vlc.msg.warn("subhub: missing functions: " .. table.concat(missing, ", "))
  else
    vlc.msg.dbg("subhub: all needed functions are available")
    safe(run_auto)()
  end
end

function deactivate()
  if dlg then
    safe(save_prefs)()
    dlg:delete()
  end
  dlg, w, results = nil, {}, {}
  last_auto_uri = nil
end

function close()
  vlc.deactivate()
end

function input_changed()
  if dlg then
    prefill()
    safe(run_auto)()   -- only when the Auto box is checked and the video changed
  end
end

function meta_changed()
end
