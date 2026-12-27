use rio_work_contract::{MAX_INPUT, dialogue, execute, lifecycle};
use std::io::{Read, Write};
fn main() -> std::process::ExitCode {
    let args: Vec<_> = std::env::args_os().skip(1).collect();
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
