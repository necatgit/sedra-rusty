//! SEDRA: exit codes of the `kaspad` binary for options that print and exit (sedra-project#13).

use std::process::{Command, Output};

fn kaspad(arg: &str) -> Output {
    Command::new(env!("CARGO_BIN_EXE_kaspad")).arg(arg).output().unwrap()
}

#[test]
fn sedra_version_and_help_exit_zero() {
    for (arg, expected) in [("--version", "(rusty-kaspa v"), ("-V", "(rusty-kaspa v"), ("--help", "--appdir"), ("-h", "--appdir")] {
        let output = kaspad(arg);
        assert!(String::from_utf8_lossy(&output.stdout).contains(expected), "{arg} printed {output:?}");
        assert_eq!(output.status.code(), Some(0), "{arg}");
    }
}

#[test]
fn sedra_invalid_argument_exits_one() {
    let output = kaspad("--no-such-option");
    assert!(String::from_utf8_lossy(&output.stdout).contains("--no-such-option"), "printed {output:?}");
    assert_eq!(output.status.code(), Some(1));
}
