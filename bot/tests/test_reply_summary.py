from claude_assistant.reply_summary import flatten, split_summary


def test_a_reply_without_the_marker_has_no_summary():
    assert split_summary("  Just an answer.\n") == (None, "Just an answer.")


def test_the_block_is_the_summary_and_the_rest_the_report():
    text = "[SUMMARY]\nDone, and deployed.\n[/SUMMARY]\n\n## What changed\n- a\n- b\n"
    assert split_summary(text) == ("Done, and deployed.", "## What changed\n- a\n- b")


def test_text_before_the_block_stays_in_the_report():
    summary, report = split_summary("Intro.\n[SUMMARY]Short.[/SUMMARY]\nLong.")
    assert summary == "Short." and report.startswith("Intro.") and report.endswith("Long.")


def test_an_empty_block_or_one_with_no_report_is_no_summary():
    assert split_summary("[SUMMARY]  [/SUMMARY]The answer.") == (None, "The answer.")
    assert split_summary("[SUMMARY]All of it.[/SUMMARY]") == (None, "All of it.")


def test_stray_markers_are_removed():
    assert split_summary("[SUMMARY]Unclosed and long.") == (None, "Unclosed and long.")
    summary, report = split_summary("[SUMMARY]A[/SUMMARY]B [SUMMARY]C[/SUMMARY]")
    assert summary == "A" and "[" not in report


def test_flatten_puts_the_summary_first():
    assert flatten("[SUMMARY]Short.[/SUMMARY]\nLong.") == "Short.\n\nLong."
    assert flatten("Plain.") == "Plain."
