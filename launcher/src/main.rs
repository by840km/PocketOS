mod boot;
mod supervisor;
use std::io::Read;
use std::process::Stdio;
use std::{
    env, fs,
    path::{Path, PathBuf},
    process::{self, Command},
};

#[derive(Clone, Copy, PartialEq, Eq)]
enum Accel {
    Auto,
    Tcg,
    Whpx,
    Kvm,
}

#[derive(Clone, Copy, PartialEq, Eq)]
enum Graphics {
    Auto,
    Virgl,
    Software,
}

#[derive(Clone)]
struct Options {
    root: PathBuf,
    action: String,
    memory: u32,
    accel: Accel,
    graphics: Graphics,
    cpus: u32,
}

fn parse(args: impl IntoIterator<Item = String>, default_root: PathBuf) -> Result<Options, String> {
    let mut opts = Options {
        root: default_root,
        action: "start".into(),
        memory: 4096,
        accel: Accel::Auto,
        graphics: Graphics::Auto,
        cpus: std::thread::available_parallelism()
            .map(|n| n.get().saturating_sub(2).clamp(2, 4) as u32)
            .unwrap_or(2),
    };
    let mut args = args.into_iter();
    while let Some(arg) = args.next() {
        match arg.as_str() {
            "doctor" | "start" | "plan" => opts.action = arg,
            "--root" => opts.root = PathBuf::from(args.next().ok_or("Missing --root value")?),
            "--memory" => {
                opts.memory = args
                    .next()
                    .ok_or("Missing --memory value")?
                    .parse()
                    .map_err(|_| "Invalid RAM value")?;
                if !(2048..=16384).contains(&opts.memory) {
                    return Err("RAM must be 2048..16384 MiB".into());
                }
            }
            "--cpus" => {
                opts.cpus = args
                    .next()
                    .ok_or("Missing --cpus value")?
                    .parse()
                    .map_err(|_| "Invalid CPU count")?;
                if !(1..=8).contains(&opts.cpus) {
                    return Err("CPU count must be 1..8".into());
                }
            }
            "--graphics" => {
                opts.graphics = match args.next().as_deref() {
                    Some("auto") => Graphics::Auto,
                    Some("virgl") => Graphics::Virgl,
                    Some("software") => Graphics::Software,
                    _ => return Err("Use --graphics auto, virgl or software".into()),
                };
            }
            "--accel" => {
                opts.accel = match args.next().as_deref() {
                    Some("auto") => Accel::Auto,
                    Some("tcg") => Accel::Tcg,
                    Some("whpx") if cfg!(windows) => Accel::Whpx,
                    Some("kvm") if cfg!(target_os = "linux") => Accel::Kvm,
                    _ => return Err(
                        "Use --accel auto, tcg or the host accelerator (Linux: kvm, Windows: whpx)"
                            .into(),
                    ),
                }
            }
            _ => return Err(format!("Unknown argument: {arg}")),
        }
    }
    Ok(opts)
}

fn drive_value(path: &Path) -> Result<String, String> {
    let text = path.to_str().ok_or("Disk path is not valid Unicode")?;
    // QEMU parses commas in -drive separately from Windows argument quoting.
    Ok(format!(
        "file={},format=qcow2,if=virtio,readonly=on",
        text.replace(',', ",,")
    ))
}

fn qemu_args(opts: &Options) -> Result<Vec<String>, String> {
    let slow = cfg!(target_os = "linux") && matches!(opts.accel, Accel::Tcg);
    let mut args = Vec::<String>::new();
    if cfg!(windows) {
        args.extend(["-L".into(), "share".into()]);
    }
    if matches!(opts.accel, Accel::Kvm) {
        args.extend(["-cpu".into(), "host".into()]);
    }
    args.extend([
        "-name".into(),
        "PocketOS".into(),
        "-nodefaults".into(),
        "-no-user-config".into(),
        "-monitor".into(),
        "none".into(),
        "-parallel".into(),
        "none".into(),
        "-machine".into(),
        format!(
            "q35,accel={}",
            match opts.accel {
                Accel::Auto if cfg!(target_os = "linux") => "kvm:tcg",
                Accel::Auto => "whpx:tcg",
                Accel::Kvm => "kvm",
                Accel::Tcg => "tcg",
                Accel::Whpx => "whpx",
            }
        ),
        "-m".into(),
        opts.memory.to_string(),
        "-smp".into(),
        opts.cpus.to_string(),
        "-drive".into(),
        drive_value(Path::new("../system/pocketos.qcow2"))?,
        "-vga".into(),
        "none".into(),
        "-device".into(),
        if slow && opts.graphics == Graphics::Software {
            "virtio-vga,xres=1280,yres=720"
        } else if opts.graphics == Graphics::Software {
            "virtio-vga,xres=1920,yres=1080"
        } else {
            "virtio-vga-gl,xres=1920,yres=1080"
        }
        .into(),
        "-display".into(),
        if opts.graphics == Graphics::Software {
            if cfg!(target_os = "linux") {
                "gtk,gl=off"
            } else {
                "sdl,gl=off"
            }
        } else {
            if cfg!(target_os = "linux") {
                "gtk,gl=on"
            } else {
                "sdl,gl=on"
            }
        }
        .into(),
        "-device".into(),
        "virtio-rng-pci".into(),
        "-device".into(),
        "qemu-xhci".into(),
        "-device".into(),
        "usb-tablet".into(),
        "-netdev".into(),
        "user,id=net0".into(),
        "-device".into(),
        "virtio-net-pci,netdev=net0".into(),
        "-kernel".into(),
        "../system/vmlinuz".into(),
        "-initrd".into(),
        "../system/initrd.img".into(),
        "-append".into(),
        if opts.graphics == Graphics::Software {
            "console=ttyS0,115200 console=tty0 rw quiet loglevel=3"
        } else {
            "console=ttyS0,115200 console=tty0 rw quiet loglevel=3 pocketos.gfx=3d"
        }
        .into(),
    ]);
    if slow {
        args.last_mut().unwrap().push_str(" pocketos.slow=1");
    }
    Ok(args)
}

fn emulator(root: &Path) -> PathBuf {
    if cfg!(target_os = "linux") {
        PathBuf::from("qemu-system-x86_64")
    } else {
        root.join("qemu/qemu-system-x86_64.exe")
    }
}

fn missing(root: &Path) -> Vec<PathBuf> {
    let mut files = vec![
        "system/pocketos.qcow2",
        "system/vmlinuz",
        "system/initrd.img",
    ];
    if cfg!(windows) {
        files.extend(["qemu/qemu-system-x86_64.exe", "qemu/share/bios-256k.bin"]);
    }
    let mut absent: Vec<PathBuf> = files
        .iter()
        .map(|p| root.join(p))
        .filter(|p| !p.is_file() || fs::metadata(p).map(|m| m.len() == 0).unwrap_or(true))
        .collect();
    if cfg!(target_os = "linux")
        && Command::new(emulator(root))
            .arg("--version")
            .output()
            .map_or(true, |r| !r.status.success())
    {
        absent.push(emulator(root));
    }
    absent
}

// A Wayland/GTK exit can close the progress pipe while the guest is running.
// Status is best effort: a broken pipe must not drop the VM's supervisor.
macro_rules! notify_ui {
    ($($arg:tt)*) => {{
        use std::io::Write;
        let _ = writeln!(std::io::stdout().lock(), $($arg)*);
    }};
}

fn run() -> Result<(), String> {
    let exe = env::current_exe().map_err(|e| e.to_string())?;
    let opts = parse(
        env::args().skip(1),
        exe.parent().ok_or("No executable directory")?.into(),
    )?;
    // Canonicalizing also makes paths independent of QEMU's working directory.
    let opts = Options {
        root: fs::canonicalize(&opts.root).map_err(|e| format!("Invalid runtime root: {e}"))?,
        ..opts
    };
    let absent = missing(&opts.root);
    println!(
        "PocketOS development core 0.4.0\nRuntime: {}",
        opts.root.display()
    );
    for p in &absent {
        println!("MISSING: {}", p.display());
    }
    if opts.action == "doctor" {
        if !absent.is_empty() {
            return Err("Runtime incomplete. See docs/BUILD.md.".into());
        }
        println!("System files and emulator found. Guest boot has not been tested by doctor.");
        return Ok(());
    }
    #[cfg(target_os = "linux")]
    let opts = Options {
        graphics: match opts.graphics {
            Graphics::Auto if matches!(opts.accel, Accel::Kvm)
                && env::var_os("POCKETOS_EMBED_DIR").is_some()
                && env::var_os("POCKETOS_RENDER_NODE").is_some() => Graphics::Auto,
            Graphics::Auto => Graphics::Software,
            explicit => explicit,
        },
        ..opts
    };
    let args = qemu_args(&opts)?;
    if opts.action == "plan" {
        println!("Executable: {}", emulator(&opts.root).display());
        for arg in args {
            println!("ARG: {arg}");
        }
        return Ok(());
    }
    if !absent.is_empty() {
        return Err("Cannot start: required runtime files are missing".into());
    }
    if !cfg!(any(windows, target_os = "linux")) {
        return Err("Unsupported PocketOS host".into());
    }
    let mut graphics = opts.graphics;
    loop {
        let active = Options {
            graphics,
            ..opts.clone()
        };
        let (outcome, errors, was_ready) = launch(&active)?;
        match outcome {
            supervisor::Outcome::MediaRemoved => {
                notify_ui!("USB removed: PocketOS closed. Volatile session discarded.");
                return Ok(());
            }
            supervisor::Outcome::Exited(false)
                if graphics == Graphics::Auto && (!was_ready || graphics_error(&errors)) =>
            {
                eprintln!("3D initialization failed. Retrying software graphics; performance will be lower.");
                notify_ui!("UI:RETRY");
                graphics = Graphics::Software;
            }
            supervisor::Outcome::StartupTimeout if graphics == Graphics::Auto => {
                notify_ui!("UI:RETRY");
                graphics = Graphics::Software;
            }
            supervisor::Outcome::StartupTimeout => {
                return Err(format!("Desktop startup timed out: {errors}"))
            }
            supervisor::Outcome::Exited(false) => return Err(format!("QEMU failed: {errors}")),
            supervisor::Outcome::Exited(true) => break,
        }
    }
    notify_ui!("QEMU exited. This does not verify cloud upload completion.");
    Ok(())
}

fn graphics_error(errors: &str) -> bool {
    let lower = errors.to_ascii_lowercase();
    ["opengl", "virgl", "egl", "glx", "sdl"]
        .iter()
        .any(|word| lower.contains(word))
}

fn select_browser(args: &mut [String], browser: &str) -> Result<(), String> {
    match browser {
        "firefox" | "tor" | "chrome" | "librewolf" | "waterfox" | "brave" | "zen" => {
            let kernel = args.last_mut().ok_or("Missing kernel arguments")?;
            kernel.push_str(&format!(" pocketos.browser={browser}"));
        }
        _ => return Err("Unknown browser selection".into()),
    }
    Ok(())
}

fn attach_profile(args: &mut Vec<String>, pipe: &str, fresh: bool) -> Result<(), String> {
    #[cfg(target_os = "linux")]
    if pipe != "/proc/self/fd/0" {
        return Err("Invalid profile descriptor".into());
    }
    #[cfg(not(target_os = "linux"))]
    let id = pipe
        .strip_prefix(r"\\.\pipe\PocketOS-")
        .ok_or("Invalid profile pipe")?;
    #[cfg(not(target_os = "linux"))]
    if id.len() != 32 || !id.bytes().all(|b| b.is_ascii_hexdigit()) {
        return Err("Invalid profile pipe".into());
    }
    let cmdline = args.last_mut().ok_or("Missing kernel arguments")?;
    cmdline.push_str(" pocketos.profile=1");
    if fresh {
        cmdline.push_str(" pocketos.initialize=1");
    }
    args.extend([
        "-object".into(),
        format!("secret,id=profile,file={pipe}"),
        "-drive".into(),
        "file=../profile.luks,format=luks,key-secret=profile,if=none,id=home".into(),
        "-device".into(),
        "virtio-blk-pci,drive=home,serial=PocketOSHome".into(),
    ]);
    Ok(())
}

#[cfg(target_os = "linux")]
fn embed_display(args: &mut Vec<String>, directory: &Path) -> Result<(), String> {
    let path = directory.to_str().ok_or("Invalid display directory")?;
    if !directory.is_absolute() || path.contains(',') || path.len() > 90 {
        return Err("Invalid local display path".into());
    }
    let display = args
        .iter()
        .position(|v| v == "-display")
        .ok_or("Missing display option")?;
    let gl = args[display + 1].ends_with("gl=on");
    args[display + 1] = if gl {
        let node = env::var("POCKETOS_RENDER_NODE").map_err(|_| "No GPU render node")?;
        let number = node.strip_prefix("/dev/dri/renderD").ok_or("Invalid GPU device")?;
        if number.parse::<u32>().is_err() {
            return Err("Invalid GPU device".into());
        }
        format!("egl-headless,rendernode={node}")
    } else {
        "none".into()
    };

    args.extend([
        "-vnc".into(),
        format!("unix:{path}/screen"),
        "-qmp".into(),
        format!("unix:{path}/control,server=on,wait=off"),
    ]);
    Ok(())
}

fn launch(opts: &Options) -> Result<(supervisor::Outcome, String, bool), String> {
    #[cfg(windows)]
    let volume = supervisor::windows::Volume::capture(&opts.root)?;
    let channel = boot::BootChannel::new()?;
    let mut args = qemu_args(opts)?;
    #[cfg(target_os = "linux")]
    if opts.graphics == Graphics::Software {
        args.last_mut().ok_or("Missing kernel arguments")?.push_str(" pocketos.software=1");
    }
    #[cfg(windows)]
    if let Some(boot) = env::var_os("POCKETOS_WIN_BOOT") {
        let path = PathBuf::from(boot);
        if !path.is_absolute() || path.file_name() != Some(std::ffi::OsStr::new("boot.img")) {
            return Err("Invalid Windows session image".into());
        }
        let initrd = args.iter().position(|v| v == "-initrd").ok_or("Missing initrd")?;
        args[initrd+1] = path.into_os_string().into_string().map_err(|_| "Invalid session path")?;
    }
    #[cfg(target_os = "linux")]
    if let Ok(path) = env::var("POCKETOS_ADMIN_INITRD") {
        let (pid, fd) = path.strip_prefix("/proc/").and_then(|v| v.split_once("/fd/"))
            .ok_or("Invalid guest RAM image")?;
        if pid.parse::<u32>().is_err() || fd.parse::<u32>().is_err()
            || env::var_os("POCKETOS_PROFILE_PIPE").is_none()
            || env::var_os("POCKETOS_TEMP_INITRD").is_some() {
            return Err("Invalid personal session RAM image".into());
        }
        let index = args.iter().position(|v| v == "-initrd").ok_or("Missing initrd")?;
        args[index+1] = path;
    }
    #[cfg(target_os = "linux")]
    if env::var("POCKETOS_TEMP_INITRD").as_deref() == Ok("1") {
        if env::var_os("POCKETOS_PROFILE_PIPE").is_some() {
            return Err("Personal and temporary sessions are mutually exclusive".into());
        }
        let initrd = args
            .iter()
            .position(|v| v == "-initrd")
            .ok_or("Missing initrd")?;
        args[initrd + 1] = "/proc/self/fd/0".into();
    }
    if let Ok(browser) = env::var("POCKETOS_BROWSER") {
        select_browser(&mut args, &browser)?;
    }
    if let Ok(pipe) = env::var("POCKETOS_PROFILE_PIPE") {
        let fresh = env::var("POCKETOS_PROFILE_NEW").as_deref() == Ok("1");
        attach_profile(&mut args, &pipe, fresh)?;
    }
    args.extend([
        "-chardev".into(),
        format!("socket,id=boot,host=127.0.0.1,port={}", channel.port),
        "-serial".into(),
        "chardev:boot".into(),
    ]);
    notify_ui!("UI:START");
    #[cfg(target_os = "linux")]
    let media = fs::metadata(&opts.root).map_err(|e| e.to_string())?;
    let mut command = Command::new(emulator(&opts.root));
    #[cfg(target_os = "linux")]
    {
        use std::os::unix::process::CommandExt;
        // A killed launcher must not leave the writable guest running on its own.
        let parent = process::id();
        unsafe {
            command.pre_exec(move || {
                extern "C" {
                    fn prctl(option: i32, arg: usize, arg3: usize, arg4: usize, arg5: usize)
                        -> i32;
                    fn getppid() -> i32;
                }
                // PR_SET_PDEATHSIG, SIGKILL. Only async-signal-safe work after fork.
                if prctl(1, 9, 0, 0, 0) != 0 {
                    return Err(std::io::Error::last_os_error());
                }
                if getppid() as u32 != parent {
                    return Err(std::io::Error::from(std::io::ErrorKind::Interrupted));
                }
                Ok(())
            });
        }
    }
    #[cfg(target_os = "linux")]
    if let Some(directory) = env::var_os("POCKETOS_EMBED_DIR") {
        embed_display(&mut args, Path::new(&directory))?;
    }
    #[cfg(target_os = "linux")]
    notify_ui!("UI:{}", if opts.graphics == Graphics::Software { "SOFTWARE" } else { "VIRGL" });
    let mut child = command
        .args(args)
        .current_dir(opts.root.join(if cfg!(target_os = "linux") {
            "system"
        } else {
            "qemu"
        }))
        .stderr(Stdio::piped())
        .spawn()
        .map_err(|e| format!("Could not start QEMU: {e}"))?;
    #[cfg(windows)]
    if env::var("POCKETOS_PRIORITY").as_deref() != Ok("normal") {
        use std::os::windows::io::AsRawHandle;
        #[link(name = "kernel32")]
        unsafe extern "system" {
            fn SetPriorityClass(process: *mut std::ffi::c_void, priority: u32) -> i32;
        }
        // ABOVE_NORMAL_PRIORITY_CLASS is local to this child, never high/realtime.
        if unsafe { SetPriorityClass(child.as_raw_handle(), 0x8000) } == 0 {
            eprintln!("Using normal QEMU priority: {}", std::io::Error::last_os_error());
        }
    }
    #[cfg(windows)]
    let _job = match supervisor::windows::Job::attach(&child) {
        Ok(job) => job,
        Err(error) => {
            let _ = child.kill();
            let _ = child.wait();
            return Err(format!("Cannot supervise VM: {error}"));
        }
    };
    let mut pipe = child.stderr.take().ok_or("Missing QEMU stderr")?;
    let reader = std::thread::spawn(move || {
        let mut data = Vec::new();
        let mut buffer = [0u8; 4096];
        while let Ok(count) = pipe.read(&mut buffer) {
            if count == 0 {
                break;
            }
            data.extend_from_slice(&buffer[..count]);
            if data.len() > 65536 {
                data.drain(..data.len() - 65536);
            }
        }
        String::from_utf8_lossy(&data).into_owned()
    });
    let mut last_stage = String::from("START");
    let mut ready = false;
    let mut profile_ready = env::var_os("POCKETOS_PROFILE_PIPE").is_none();
    let mut desktop_ready = false;
    let mut timeout = false;
    let mut failed = false;
    let start = std::time::Instant::now();
    #[cfg(windows)]
    let pid = child.id();
    let outcome = supervisor::supervise(
        &mut child,
        || {
            #[cfg(windows)]
            if !volume.present() {
                return false;
            }
            #[cfg(target_os = "linux")]
            {
                use std::os::unix::fs::MetadataExt;
                if !fs::metadata(&opts.root)
                    .is_ok_and(|m| m.dev() == media.dev() && m.ino() == media.ino())
                {
                    return false;
                }
            }
            while let Ok(stage) = channel.events.try_recv() {
                last_stage = stage.clone();
                match stage.as_str() {
                    "PROFILE" => {
                        profile_ready = true;
                        notify_ui!("UI:PROFILE");
                    }
                    "READY" if !profile_ready => {
                        failed = true;
                        notify_ui!("UI:ERROR:profile-initrd-required");
                    }
                    "READY" => {
                        desktop_ready = true;
                    }
                    value if value.starts_with("ERROR") => {
                        failed = true;
                        notify_ui!("UI:{}", value);
                    }
                    _ => notify_ui!("UI:{}", stage),
                }
            }
            #[cfg(windows)]
            if desktop_ready && !ready && boot::window(pid, true) {
                ready = true;
                notify_ui!("UI:READY");
            }
            #[cfg(target_os = "linux")]
            if desktop_ready && !ready {
                ready = true;
                notify_ui!("UI:READY");
            }
            if !ready {
                #[cfg(windows)]
                if !desktop_ready {
                    boot::window(pid, false);
                }
                if failed || start.elapsed() > std::time::Duration::from_secs(180) {
                    timeout = true;
                    return false;
                }
            }
            #[cfg(windows)]
            {
                true
            }
            #[cfg(not(windows))]
            {
                true
            }
        },
        std::time::Duration::from_millis(250),
    )?;
    #[cfg(windows)]
    drop(_job);
    let code = child
        .try_wait()
        .ok()
        .flatten()
        .and_then(|status| status.code())
        .unwrap_or(-1);
    Ok((
        if timeout {
            supervisor::Outcome::StartupTimeout
        } else {
            outcome
        },
        reader
            .join()
            .map(|text| {
                format!(
                    "Exit code {:#010x}. Last stage: {}. {}",
                    code as u32, last_stage, text
                )
            })
            .unwrap_or_else(|_| "Could not collect QEMU diagnostics".into()),
        ready,
    ))
}

fn main() {
    if let Err(e) = run() {
        eprintln!("PocketOS: {e}");
        process::exit(1);
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    #[test]
    fn rejects_unreasonable_ram_and_unknown_accel() {
        for args in [
            vec!["--memory", "0"],
            vec!["--accel", "invalid"],
            vec!["--root"],
        ] {
            assert!(parse(args.into_iter().map(String::from), PathBuf::from(".")).is_err());
        }
    }
    #[test]
    fn runtime_follows_explicit_root_not_drive_letter() {
        let opts = parse(
            ["start", "--root", "E:/Pocket OS"].map(String::from),
            PathBuf::from("."),
        )
        .unwrap();
        let args = qemu_args(&opts).unwrap();
        assert!(args
            .iter()
            .any(|a| a == "file=../system/pocketos.qcow2,format=qcow2,if=virtio,readonly=on"));
        assert!(!args
            .iter()
            .any(|a| a.contains("PhysicalDrive") || a == "-cdrom"));
    }
    #[test]
    fn browser_without_profile_does_not_attach_home() {
        let options = parse(Vec::<String>::new(), PathBuf::from(".")).unwrap();
        let mut args = qemu_args(&options).unwrap();
        select_browser(&mut args, "firefox").unwrap();
        assert!(args.last().unwrap().ends_with(" pocketos.browser=firefox"));
        assert!(!args
            .iter()
            .any(|a| a.contains("profile.luks") || a.contains("pocketos.profile=")));
        assert!(select_browser(&mut args, "bad pocketos.profile=1").is_err());
    }

    #[cfg(target_os = "linux")]
    #[test]
    fn embedded_linux_desktop_uses_only_private_unix_sockets() {
        let options = parse(Vec::<String>::new(), PathBuf::from(".")).unwrap();
        let mut options = options;
        options.graphics = Graphics::Software;
        let mut args = qemu_args(&options).unwrap();
        embed_display(&mut args, Path::new("/tmp/pocketos-test")).unwrap();
        assert!(args
            .windows(2)
            .any(|p| p[0] == "-display" && p[1] == "none"));
        assert!(args.iter().any(|a| a == "unix:/tmp/pocketos-test/screen"));
        assert!(args
            .iter()
            .any(|a| a == "unix:/tmp/pocketos-test/control,server=on,wait=off"));
        assert!(!args.iter().any(|a| a.starts_with("gtk,")));
        assert!(embed_display(&mut args, Path::new("not-local")).is_err());
    }

    #[cfg(target_os = "linux")]
    #[test]
    fn linux_emulation_reduces_the_framebuffer() {
        let mut options = parse(Vec::<String>::new(), PathBuf::from(".")).unwrap();
        options.accel = Accel::Tcg;
        options.graphics = Graphics::Software;
        let args = qemu_args(&options).unwrap();
        assert!(args.iter().any(|a| a.contains("xres=1280,yres=720")));
        assert!(args.last().unwrap().contains("pocketos.slow=1"));
        options.accel = Accel::Kvm;
        let fast = qemu_args(&options).unwrap();
        assert!(fast.iter().any(|a| a == "host"));
        assert!(!fast.last().unwrap().contains("pocketos.slow=1"));
    }

    #[test]
    fn temporary_session_has_only_the_read_only_base() {
        let opts = parse(Vec::<String>::new(), PathBuf::from(".")).unwrap();
        let args = qemu_args(&opts).unwrap();
        assert_eq!(args.iter().filter(|arg| *arg == "-drive").count(), 1);
        assert!(args
            .iter()
            .any(|arg| arg.ends_with("if=virtio,readonly=on")));
        assert!(!args.iter().any(|arg| {
            arg.contains("profile.luks")
                || arg.contains("pocketos.profile=")
                || arg.contains("pocketos.initialize=")
                || arg.contains("pocketos.browser=")
                || arg.contains("PocketOSHome")
        }));
    }

    #[test]
    fn auto_acceleration_has_software_fallback() {
        let opts = parse(Vec::<String>::new(), PathBuf::from(".")).unwrap();
        assert!(qemu_args(&opts).unwrap().iter().any(|a| a
            == if cfg!(target_os = "linux") {
                "q35,accel=kvm:tcg"
            } else {
                "q35,accel=whpx:tcg"
            }));
    }
    #[test]
    fn profile_uses_a_pipe_and_only_initializes_new_disks() {
        let options = parse(Vec::<String>::new(), PathBuf::from(".")).unwrap();
        for fresh in [true, false] {
            let mut args = qemu_args(&options).unwrap();
            #[cfg(target_os = "linux")]
            let pipe = "/proc/self/fd/0";
            #[cfg(not(target_os = "linux"))]
            let pipe = r"\\.\pipe\PocketOS-1234567890abcdef1234567890abcdef";
            attach_profile(&mut args, pipe, fresh).unwrap();
            let kernel = &args[args.iter().position(|v| v == "-append").unwrap() + 1];
            assert!(kernel.contains("pocketos.profile=1"));
            assert_eq!(kernel.contains("pocketos.initialize=1"), fresh);
            assert!(args.contains(&format!("secret,id=profile,file={pipe}")));
            assert!(args
                .iter()
                .any(|arg| arg.contains("format=luks,key-secret=profile")));
        }
        assert!(attach_profile(&mut qemu_args(&options).unwrap(), "bad,pipe", true).is_err());
    }

    #[test]
    fn software_profile_is_explicit_and_does_not_request_3d() {
        let opts = parse(
            ["--graphics", "software", "--cpus", "4"].map(String::from),
            PathBuf::from("."),
        )
        .unwrap();
        let args = qemu_args(&opts).unwrap();
        assert!(args.iter().any(|a| a
            == if cfg!(target_os = "linux") {
                "gtk,gl=off"
            } else {
                "sdl,gl=off"
            }));
        assert!(!args
            .iter()
            .any(|a| a.contains("virtio-vga-gl") || a.contains("pocketos.gfx=3d")));
        assert!(args.iter().any(|a| a.contains("readonly=on")));
        assert!(!graphics_error("disk image is missing"));
        assert!(graphics_error("OpenGL initialization failed"));
    }
    #[test]
    fn escapes_qemu_option_separator() {
        assert_eq!(
            drive_value(Path::new("D:/my,usb/disk.qcow2")).unwrap(),
            "file=D:/my,,usb/disk.qcow2,format=qcow2,if=virtio,readonly=on"
        );
    }
}
