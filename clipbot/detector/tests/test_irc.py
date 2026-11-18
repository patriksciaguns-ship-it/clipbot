from clipbot.detector.irc import backoff_delay, login_lines, parse_privmsg, pong_for


def test_parse_privmsg():
    msg = parse_privmsg(":bob!bob@bob.tmi.twitch.tv PRIVMSG #SomeChannel :KEKW that was : great\r\n")
    assert msg.channel == "somechannel"
    assert msg.user == "bob"
    assert msg.text == "KEKW that was : great"


def test_parse_privmsg_with_tags():
    line = "@badge-info=;color=#FF0000 :amy!amy@amy.tmi.twitch.tv PRIVMSG #chan :W"
    msg = parse_privmsg(line)
    assert (msg.channel, msg.user, msg.text) == ("chan", "amy", "W")


def test_parse_ignores_other_lines():
    assert parse_privmsg(":tmi.twitch.tv 001 justinfan123 :Welcome, GLHF!") is None
    assert parse_privmsg(":justinfan1!justinfan1@justinfan1.tmi.twitch.tv JOIN #chan") is None
    assert parse_privmsg("PING :tmi.twitch.tv") is None
    assert parse_privmsg("") is None


def test_ping_pong():
    assert pong_for("PING :tmi.twitch.tv\r\n") == "PONG :tmi.twitch.tv"
    assert pong_for(":bob!bob@bob.tmi.twitch.tv PRIVMSG #chan :PING") is None


def test_login_is_anonymous_and_joins_channels():
    lines = login_lines(["Alpha", "beta"])
    assert lines[0] == "PASS SCHMOOPIIE"
    assert lines[1].startswith("NICK justinfan")
    assert lines[2:] == ["JOIN #alpha", "JOIN #beta"]


def test_backoff_grows_and_caps():
    assert 0.5 <= backoff_delay(0) <= 1
    assert 4 <= backoff_delay(3) <= 8
    assert 30 <= backoff_delay(20) <= 60
