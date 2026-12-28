use rio_work_contract::{MAX_INPUT, dialogue, execute, lifecycle};
use std::io::{self, Read, Write};

// Private inherited pipes only. Each connection starts at sequence 1. No
// argument, ledger, adapter or decision state is kept between frames.
fn lifecycle_stream(mut input: impl Read, output: impl Write) -> io::Result<()> {
    let mut sequence = 0u64;
    let mut header = [0; 12]; // u64 sequence + u32 byte length, little endian
    let mut request = Vec::new();
    let mut output = io::BufWriter::with_capacity(12 + 1023, output);
    loop {
        match input.read(&mut header[..1]) {
            Ok(0) => return Ok(()), // clean EOF only at a frame boundary
            Ok(_) => (),
            Err(err) if err.kind() == io::ErrorKind::Interrupted => continue,
            Err(err) => return Err(err),
        }
        input.read_exact(&mut header[1..])?;
        let next = u64::from_le_bytes(header[..8].try_into().unwrap());
        let size = u32::from_le_bytes(header[8..].try_into().unwrap()) as usize;
        if sequence.checked_add(1) != Some(next) || !(1..=lifecycle::MAX_INPUT).contains(&size) {
            return Err(io::ErrorKind::InvalidData.into());
        }
        request.resize(size, 0);
        input.read_exact(&mut request)?;
        let response = lifecycle::execute(&request).map_err(|_| io::ErrorKind::InvalidData)?;
        // The one-shot limit is 1024 bytes including its trailing newline.
        if !(1..=1023).contains(&response.len()) {
            return Err(io::ErrorKind::InvalidData.into());
        }
        header[8..].copy_from_slice(&(response.len() as u32).to_le_bytes());
        output.write_all(&header)?;
        output.write_all(&response)?;
        output.flush()?;
        sequence = next;
    }
}

fn main() -> std::process::ExitCode {
    let args: Vec<_> = std::env::args_os().skip(1).collect();
    if args.len() == 1 && args[0] == "--lifecycle-stream-v1" {
        return if lifecycle_stream(io::stdin().lock(), io::stdout().lock()).is_ok() {
            std::process::ExitCode::SUCCESS
        } else {
            std::process::ExitCode::FAILURE
        };
    }
    let is_dialogue = args.len() == 1 && args[0] == "--dialogue-v1";
    let is_lifecycle = args.len() == 1 && args[0] == "--lifecycle-v1";
    if !args.is_empty() && !is_dialogue && !is_lifecycle {
        return std::process::ExitCode::FAILURE;
    }
    let limit = if is_dialogue {
        dialogue::MAX_INPUT
    } else if is_lifecycle {
        lifecycle::MAX_INPUT
    } else {
        MAX_INPUT
    };
    let mut input = Vec::new();
    let result = std::io::stdin()
        .take((limit + 1) as u64)
        .read_to_end(&mut input)
        .map_err(|_| ())
        .and_then(|_| {
            if is_dialogue {
                dialogue::execute(&input)
            } else if is_lifecycle {
                lifecycle::execute(&input)
            } else {
                execute(&input)
            }
            .map_err(|_| ())
        });
    match result {
        Ok(mut bytes) => {
            bytes.push(b'\n');
            if std::io::stdout().write_all(&bytes).is_ok() {
                std::process::ExitCode::SUCCESS
            } else {
                std::process::ExitCode::FAILURE
            }
        }
        Err(()) => {
            let code = if is_dialogue {
                b"{\"ok\":false,\"code\":\"INVALID_DIALOGUE_DECISION\"}\n".as_slice()
            } else if is_lifecycle {
                b"{\"ok\":false,\"code\":\"INVALID_LIFECYCLE\"}\n".as_slice()
            } else {
                b"{\"ok\":false,\"code\":\"INVALID_CONTRACT\"}\n".as_slice()
            };
            let _ = std::io::stdout().write_all(code);
            std::process::ExitCode::FAILURE
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    const CLAIM: &[u8] = br#"{"kind":"plan","before":{"id":"a","project":"p","session_id":"s","state":"QUEUED","revision":0,"owner_token":0,"fence":0},"executor":1,"decision":{"action":"claim"}}"#;
    const FINISH: &[u8] = br#"{"kind":"plan","before":{"id":"a","project":"p","session_id":"s","state":"RUNNING","revision":0,"owner_token":1,"fence":1},"executor":1,"decision":{"action":"finish","outcome":"COMPLETED"}}"#;

    fn frame(sequence: u64, body: &[u8]) -> Vec<u8> {
        [
            sequence.to_le_bytes().as_slice(),
            &(body.len() as u32).to_le_bytes(),
            body,
        ]
        .concat()
    }

    #[test]
    fn stream_recomputes_each_decision_and_echoes_its_sequence() {
        let input = [frame(1, CLAIM), frame(2, CLAIM), frame(3, FINISH)].concat();
        let mut output = Vec::new();
        lifecycle_stream(input.as_slice(), &mut output).unwrap();
        let claim = lifecycle::execute(CLAIM).unwrap();
        let finish = lifecycle::execute(FINISH).unwrap();
        assert_ne!(claim, finish);
        assert_eq!(
            output,
            [frame(1, &claim), frame(2, &claim), frame(3, &finish)].concat()
        );
    }

    #[test]
    fn stream_discards_bad_sequence_length_payload_and_partial_frames() {
        let mut oversize = frame(1, b"");
        oversize[8..].copy_from_slice(&((lifecycle::MAX_INPUT + 1) as u32).to_le_bytes());
        let valid = frame(1, CLAIM);
        for bad in [
            frame(2, CLAIM).as_slice(),
            oversize.as_slice(),
            frame(1, b"").as_slice(),
            frame(1, b"{}").as_slice(),
            &valid[..8],
            &valid[..valid.len() - 1],
        ] {
            let mut output = Vec::new();
            assert!(lifecycle_stream(bad, &mut output).is_err());
            assert!(output.is_empty());
        }
        let mut output = Vec::new();
        assert!(lifecycle_stream([valid.clone(), valid].concat().as_slice(), &mut output).is_err());
        assert_eq!(output, frame(1, &lifecycle::execute(CLAIM).unwrap()));
    }
}
