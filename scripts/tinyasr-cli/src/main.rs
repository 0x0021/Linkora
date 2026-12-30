//! Minimal stdin -> stdout transcription wrapper for tinyasr.
//!
//! Input: raw 16 kHz mono f32 little-endian PCM on stdin.
//! Output: UTF-8 transcript on stdout; errors go to stderr with non-zero exit.
//!
//! Models are decompressed .tzf / .onnx / .tpar files prepared by
//! scripts/setup_tinyasr.sh (tinyasr itself does not accept .gz).

use std::env;
use std::io::{self, Read};
use std::process::ExitCode;

fn parse_arg(args: &[String], i: &mut usize, flag: &str) -> Result<String, String> {
    *i += 1;
    args.get(*i)
        .cloned()
        .ok_or_else(|| format!("missing value for {flag}"))
}

fn run() -> Result<String, String> {
    let args: Vec<String> = env::args().collect();
    let mut asr = String::new();
    let mut vad = String::new();
    let mut para = String::new();
    let mut lang = String::from("zh");
    let mut threads: usize = 1;
    let mut beam: usize = 4;

    let mut i = 1;
    while i < args.len() {
        match args[i].as_str() {
            "--model" => asr = parse_arg(&args, &mut i, "--model")?,
            "--vad" => vad = parse_arg(&args, &mut i, "--vad")?,
            "--para" => para = parse_arg(&args, &mut i, "--para")?,
            "--lang" => lang = parse_arg(&args, &mut i, "--lang")?,
            "--threads" => {
                threads = parse_arg(&args, &mut i, "--threads")?
                    .parse()
                    .map_err(|_| "invalid --threads".to_string())?;
            }
            "--beam" => {
                beam = parse_arg(&args, &mut i, "--beam")?
                    .parse()
                    .map_err(|_| "invalid --beam".to_string())?;
            }
            "-h" | "--help" => {
                return Ok(String::from(
                    "usage: tinyasr-cli --model <zh.tzf> --vad <silero_vad.onnx> [--para <tinypar.tpar>] [--lang zh] [--threads N] [--beam 4] < pcm_f32le",
                ));
            }
            other => return Err(format!("unknown argument: {other}")),
        }
        i += 1;
    }
    if asr.is_empty() || vad.is_empty() {
        return Err(String::from("--model and --vad are required"));
    }

    let mut bytes = Vec::new();
    io::stdin()
        .read_to_end(&mut bytes)
        .map_err(|e| format!("read stdin: {e}"))?;
    let pcm: Vec<f32> = bytes
        .chunks_exact(4)
        .map(|c| f32::from_le_bytes([c[0], c[1], c[2], c[3]]))
        .collect();
    if pcm.is_empty() {
        return Ok(String::new());
    }

    let mut models = tinyasr::Models::load_file(&asr, &vad).map_err(|e| format!("load model: {e}"))?;
    if !para.is_empty() {
        models
            .set_para_file(Some(std::path::Path::new(&para)))
            .map_err(|e| format!("load para: {e}"))?;
    }
    models.set_threads(threads);

    let mut tr = tinyasr::Transcription::new(&models, &lang, beam)
        .map_err(|e| format!("start transcription: {e}"))?;
    // Feed in 1 s chunks to keep peak memory bounded even for long recordings.
    for chunk in pcm.chunks(16_000) {
        tr.push(chunk);
    }
    tr.finish();

    let mut out = String::new();
    let mut first = true;
    for piece in tr {
        for w in piece {
            if w.text == "\n" || w.text == "\n\n" {
                out.push_str(&w.text);
                first = true;
            } else {
                if !first && !w.join {
                    out.push(' ');
                }
                out.push_str(&w.text);
                first = false;
            }
        }
    }
    Ok(out.trim().to_string())
}

fn main() -> ExitCode {
    match run() {
        Ok(text) => {
            println!("{text}");
            ExitCode::SUCCESS
        }
        Err(e) => {
            eprintln!("tinyasr-cli: {e}");
            ExitCode::FAILURE
        }
    }
}
