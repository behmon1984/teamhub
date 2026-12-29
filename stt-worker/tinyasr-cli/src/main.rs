// SPDX-License-Identifier: GPL-3.0-or-later
//! Speech to text with tinyasr, as a separate program (tinyasr is GPL-3.0).
//!
//! usage: tinyasr-cli --dir DIR --lang fa|en|auto [--threads N] [--hotwords FILE]
//!   DIR holds model.tzf, silero_vad.onnx and tinylid.bin (the last one only for --lang auto).
//!   stdin : raw 16 kHz mono signed 16-bit little-endian PCM
//!   stdout: {"language": "fa", "duration": 1.23, "segments": [{"start": 0.1, "end": 1.0, "text": "..."}]}
//! Exit 2: bad arguments; exit 1: a file is missing or unreadable. Never prints audio or text elsewhere.

use std::fmt::Write as _;
use std::io::Read as _;
use std::path::PathBuf;
use std::process::ExitCode;

const LANGS: [&str; 2] = ["fa", "en"];

struct Args {
    dir: PathBuf,
    lang: String,
    threads: usize,
    hotwords: Option<PathBuf>,
}

fn args() -> Result<Args, String> {
    let (mut dir, mut lang, mut threads, mut hotwords) = (None, None, 1, None);
    let mut it = std::env::args().skip(1);
    while let Some(name) = it.next() {
        let value = it.next().ok_or(format!("{name}: value missing"))?;
        match name.as_str() {
            "--dir" => dir = Some(PathBuf::from(value)),
            "--lang" if value == "auto" || LANGS.contains(&value.as_str()) => lang = Some(value),
            "--threads" => threads = value.parse().ok().filter(|n| (1..=64).contains(n)).ok_or("--threads: 1..64")?,
            "--hotwords" => hotwords = Some(PathBuf::from(value)),
            _ => return Err(format!("bad argument {name}")),
        }
    }
    Ok(Args { dir: dir.ok_or("--dir missing")?, lang: lang.ok_or("--lang missing")?, threads, hotwords })
}

fn json_string(s: &str) -> String {
    let mut o = String::with_capacity(s.len() + 2);
    o.push('"');
    for c in s.chars() {
        match c {
            '"' => o.push_str("\\\""),
            '\\' => o.push_str("\\\\"),
            c if (c as u32) < 0x20 => write!(o, "\\u{:04x}", c as u32).unwrap(),
            c => o.push(c),
        }
    }
    o.push('"');
    o
}

fn run(a: &Args) -> Result<String, String> {
    let read = |p: PathBuf| std::fs::read(&p).map_err(|e| format!("{}: {e}", p.display()));
    let vad = read(a.dir.join("silero_vad.onnx"))?;
    let mut raw = Vec::new();
    std::io::stdin().lock().read_to_end(&mut raw).map_err(|e| format!("stdin: {e}"))?;
    let pcm: Vec<f32> = raw.chunks_exact(2).map(|b| f32::from(i16::from_le_bytes([b[0], b[1]])) / 32768.0).collect();
    drop(raw);

    let lang = if a.lang == "auto" {
        let mut lid = tinyasr::lid::Model::from_bytes(&read(a.dir.join("tinylid.bin"))?)?;
        lid.set_vad(&vad)?;
        lid.set_threads(a.threads);
        lid.detect(&pcm, &LANGS).map_or(LANGS[0].to_string(), |(l, _)| l)
    } else {
        a.lang.clone()
    };

    let asr = read(a.dir.join("model.tzf"))?;
    let mut models = tinyasr::Models::load(tinyasr::Files { asr: &asr, vad: &vad })?;
    drop(asr);
    models.set_threads(a.threads);
    let mut tr = tinyasr::Transcription::new(&models, &lang, tinyasr::DEFAULT_BEAM)?;
    if let Some(p) = &a.hotwords {
        let text = String::from_utf8(read(p.clone())?).map_err(|_| "--hotwords: not UTF-8")?;
        let phrases: Vec<&str> = text.lines().map(str::trim).filter(|l| !l.is_empty()).collect();
        tr.set_context_phrases(&phrases, tinyasr::DEFAULT_CONTEXT_SCORE);
    }
    tr.push(&pcm);
    tr.finish();

    let mut segments = Vec::new();
    for words in tr {
        let (Some(first), Some(last)) = (words.first(), words.last()) else { continue };
        let mut text = String::new();
        for w in &words {
            if !w.join && !text.is_empty() {
                text.push(' ');
            }
            text.push_str(&w.text);
        }
        let text = text.split_whitespace().collect::<Vec<_>>().join(" ");
        if !text.is_empty() {
            segments.push(format!(r#"{{"start": {:.2}, "end": {:.2}, "text": {}}}"#, first.start, last.end, json_string(&text)));
        }
    }
    Ok(format!(
        r#"{{"language": {}, "duration": {:.2}, "segments": [{}]}}"#,
        json_string(&lang),
        pcm.len() as f64 / f64::from(tinyasr::SAMPLE_RATE),
        segments.join(", ")
    ))
}

fn main() -> ExitCode {
    let a = match args() {
        Ok(a) => a,
        Err(e) => {
            eprintln!("tinyasr-cli: {e}");
            return ExitCode::from(2);
        }
    };
    match run(&a) {
        Ok(json) => {
            println!("{json}");
            ExitCode::SUCCESS
        }
        Err(e) => {
            eprintln!("tinyasr-cli: {e}");
            ExitCode::from(1)
        }
    }
}
