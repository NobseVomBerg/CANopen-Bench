@echo off
rem One command: pull, build the wheels of the core and of its plugins, install
rem them, start the bench. The first failing step stops the run.
rem
rem   start-bench.bat            all of that
rem   start-bench.bat nostart    all of that except the start, then exit code 0:
rem                              for CI, and for whoever only wants the
rem                              installation refreshed
rem
rem Wheels, not editable installs from the checkouts, because a wheel is what a
rem user receives: if one forgets to ship a data file, this run is where it
rem shows, not a release day. An editable install runs the source tree and
rem could never show that. Two ways of installing would also be two ways for
rem the tool to be wrong, and only one of them ever run.
rem
rem No venv: the wheels go into the python on the PATH, the one a user would
rem have, and since nothing here is an editable install, nothing in that python
rem can shadow a wheel. The plugins install the same way, so they arrive through
rem their entry points rather than through Setup > Extensions; their wheels are
rem still built and named below, for the day you want to try that upload path by
rem hand.
rem
rem Built and installed: this checkout, plugins\cob-cpcusb, and the plugin
rem projects named in start-bench.local.txt (below).
rem
rem Needs the build package, and fetches it where it is missing (below).
setlocal
rem This folder, without the trailing backslash its path comes with.
set "CORE=%~dp0"
set "CORE=%CORE:~0,-1%"
set "CPCUSB=%CORE%\plugins\cob-cpcusb"
set "LIST=%CORE%\start-bench.local.txt"
set "BENCH_DATA=%CORE%\data"

cd /d "%CORE%"                                      || goto :fail

rem The one thing the wheels need that no wheel brings. On a python that has
rem never run this script it is missing, and the run would die at the first
rem build, after the pulls, with "No module named build". Asked as "python -m
rem build" rather than "import build": a folder called build in the current
rem directory imports fine and builds nothing.
python -m build --version >nul 2>&1 || (
    echo Installing the build package into this python, once
    python -m pip install -q build                  || goto :fail
)

rem Plugin projects beyond cob-cpcusb come from start-bench.local.txt next to
rem this file: local to this machine, not committed (.gitignore). One plugin
rem project folder per line - a folder that has a pyproject.toml - relative to
rem this checkout or absolute, for example
rem     ..\cob-acme
rem Lines starting with # and blank lines are ignored. The projects are pulled,
rem built and installed in list order, after the core and cob-cpcusb. Order
rem matters when one listed package depends on another: each is installed on
rem its own, and pip looks for what a wheel depends on in the index, where a
rem package of one's own is not. The one depended on goes first.
rem Every line is checked before anything is pulled or built: a typo must not
rem silently drop a plugin.
if not exist "%LIST%" echo No start-bench.local.txt here, so only the core and cob-cpcusb are built. A file of that name with one plugin project folder per line adds more.
if exist "%LIST%" for /f "usebackq eol=# tokens=*" %%p in ("%LIST%") do call :listed_check "%%p" || goto :fail

rem --autostash, or the run dies at step one whenever something is still
rem uncommitted, which while working on a checkout is the normal case.
rem =merges: a plain --rebase flattens a merge not pushed yet into its
rem commits, and a push afterwards would publish them without it.
git pull --rebase=merges --autostash                || goto :fail
if exist "%LIST%" for /f "usebackq eol=# tokens=*" %%p in ("%LIST%") do call :listed_pull "%%p" || goto :fail

rem A wheel built from a dirty tree claims a version it is not - exactly the
rem kind of thing this run is meant to catch rather than inherit. Of a listed
rem plugin only its own folder counts: work in progress elsewhere in the same
rem repository ends up in no wheel built here.
git diff --quiet HEAD                               || set "DIRTY=1"
if exist "%LIST%" for /f "usebackq eol=# tokens=*" %%p in ("%LIST%") do call :listed_dirty "%%p"
if defined DIRTY echo WARNING: uncommitted changes - the wheels will claim a version they are not. Ctrl+C to abort. & pause >nul

rem A bench still running holds site-packages open, and pip cannot overwrite
rem a loaded .pyd: the install dies with an access-denied error and leaves a
rem half-renamed ~package behind, which breaks the next run too. --takeover
rem further down is no help, that happens when the server starts. Matched on
rem the command line rather than on an interpreter path, because there is no
rem venv to point at - so this stops benches and leaves every other python on
rem the machine alone. "exit 0" because Get-CimInstance exits non-zero when it
rem matches nothing, which is the normal case.
powershell -NoProfile -Command "Get-CimInstance Win32_Process -Filter \"Name='python.exe'\" | Where-Object { $_.CommandLine -like '*canopen_bench*' } | ForEach-Object { Stop-Process -Id $_.ProcessId -Force }; exit 0"

rem Core first: a plugin may need it in this checkout's version or later, and
rem installed before it would look for that version in the index, where it may
rem not be yet.
call :install "%CORE%" "[serial]"                   || goto :fail
rem The data folder, for a bench that has none yet. Only that: the folder is
rem the bench's own setting (Setup > Folders, remembered in
rem %APPDATA%\CANopen-Bench\settings.json), and naming it on every run would
rem undo whatever was chosen there. The bench is started from outside this
rem checkout (at the end), and from there it would not find the checkout's own
rem data folder by itself. Asked from outside the checkout too, so that it is the
rem installed wheel that answers and not the source tree.
pushd "%CORE%\.."                                   || goto :fail
python -c "from canopen_bench import usersettings as u; u.load().get('data') or u.save(data=r'%BENCH_DATA%')" || (popd & goto :fail)
popd

rem The core's install brought cob-cpcusb from the index, as its dependency.
rem This checkout's goes over it, then the listed plugins, in list order.
call :install "%CPCUSB%" ""                         || goto :fail
if exist "%LIST%" for /f "usebackq eol=# tokens=*" %%p in ("%LIST%") do call :listed_install "%%p" || goto :fail

rem What the build and the installs left behind - build\, *.egg-info, caches -
rem is stale by definition: everything that runs was installed from a wheel.
rem dist\ survives: those are the wheels named below.
call :tidy "%CORE%"
call :tidy "%CPCUSB%"
if exist "%LIST%" for /f "usebackq eol=# tokens=*" %%p in ("%LIST%") do call :listed_tidy "%%p"

echo.
echo   Wheels built here. The plugin ones can also go in through Setup ^> Extensions,
echo   to try that upload path by hand - a plugin that another one needs goes first:
for %%f in ("%CORE%\dist\*.whl") do echo     %%f
for %%f in ("%CPCUSB%\dist\*.whl") do echo     %%f
if exist "%LIST%" for /f "usebackq eol=# tokens=*" %%p in ("%LIST%") do call :listed_wheels "%%p"
echo.

if /i "%~1"=="nostart" (
    echo Everything is built and installed. The bench was not started, as asked.
    exit /b 0
)

rem Deliberately not from the checkout: python puts the current folder first
rem on the path, so starting there would run the source tree and leave the
rem wheel proving nothing.
rem --takeover: a bench left over from before - a laptop that slept through
rem the afternoon is the usual way - still holds the power supply's serial
rem port, and no other program on Windows can hand that back. It is stopped
rem here rather than in the task manager, where the only handle to grab is
rem "python" and a machine usually runs more than one.
cd /d "%CORE%\.."                                   || goto :fail
python -m canopen_bench --takeover
goto :eof

rem %1 a line of the list: its folder must be a plugin project.
:listed_check
if exist "%~f1\pyproject.toml" exit /b 0
echo *** The line "%~1" in "%LIST%" names no plugin project: there is no pyproject.toml in "%~f1".
exit /b 1

rem %1 a line of the list: pull the repository its folder is in. A folder in no
rem repository is skipped without a word. The \. after the folder is for a line
rem that ends in a backslash, which would otherwise escape the closing quote of
rem what git is given.
:listed_pull
git -C "%~f1\." rev-parse --is-inside-work-tree >nul 2>&1
if errorlevel 1 exit /b 0
echo Pulling %~f1
git -C "%~f1\." pull --rebase=merges --autostash
if errorlevel 1 exit /b 1
exit /b 0

rem %1 a line of the list: uncommitted changes in its folder, and only there.
:listed_dirty
git -C "%~f1\." rev-parse --is-inside-work-tree >nul 2>&1
if errorlevel 1 exit /b 0
git -C "%~f1\." diff --quiet HEAD -- .
if errorlevel 1 set "DIRTY=1"
exit /b 0

rem %1 a line of the list: build and install that plugin project.
:listed_install
call :install "%~f1" ""                             || exit /b 1
exit /b 0

rem %1 a line of the list: tidy its folder.
:listed_tidy
call :tidy "%~f1"
exit /b 0

rem %1 a line of the list: name its wheel.
:listed_wheels
for %%f in ("%~f1\dist\*.whl") do echo     %%f
exit /b 0

rem %1 a project directory, %2 its extras ("" for none): build and install.
rem Built and installed in two steps on purpose. The plain install resolves
rem dependencies and is a fast no-op once they are there; the forced one puts
rem this build's code in whatever the version says, because pip skips a wheel
rem whose version is already installed and the version only moves once per
rem merge - between two merges the code changes and the number does not.
:install
call :build "%~1"                                              || exit /b 1
python -m pip install -q "%WHL%%~2"                            || exit /b 1
python -m pip install -q --force-reinstall --no-deps "%WHL%"   || exit /b 1
exit /b 0

rem %1 a project directory: build its wheel, leave the path in WHL.
rem build\ goes with dist\: setuptools stages sources into build\lib and
rem refreshes a file there only when the source looks newer, while the version
rem comes straight from pyproject.toml. A stale staging directory therefore
rem ships old code under a new number - the same lie as a wheel from a dirty
rem tree, and harder to catch, because the version badge then reads correct.
:build
if exist "%~1\dist" rmdir /s /q "%~1\dist"
if exist "%~1\build" rmdir /s /q "%~1\build"
pushd "%~1"                                         || exit /b 1
echo Building %~1
python -m build --wheel                             || (popd & exit /b 1)
popd
set "WHL="
for %%f in ("%~1\dist\*.whl") do set "WHL=%%f"
if not defined WHL echo *** no wheel was built in %~1 & exit /b 1
exit /b 0

rem %1 a project directory: what the build and the installs leave behind, so a
rem listing shows what is in the repo rather than what happened to it.
:tidy
if exist "%~1\build" rmdir /s /q "%~1\build"
for /d %%d in ("%~1\*.egg-info") do rmdir /s /q "%%d"
if exist "%~1\.pytest_cache" rmdir /s /q "%~1\.pytest_cache"
if exist "%~1\.ruff_cache" rmdir /s /q "%~1\.ruff_cache"
for /d /r "%~1" %%d in (__pycache__) do if exist "%%d" rmdir /s /q "%%d"
exit /b 0

:fail
echo *** Aborted, exit code %errorlevel% - nothing after this step has run.
pause
exit /b 1
