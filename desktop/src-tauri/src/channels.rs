//! Which release to take, given what each update channel offers. No I/O here: `updates.rs` fetches the manifests.

use semver::Version;
use serde::{Deserialize, Serialize};

/// In order of stability. The chosen channel is the least stable build the user accepts.
#[derive(Clone, Copy, Debug, PartialEq, Eq, PartialOrd, Ord, Serialize, Deserialize)]
#[serde(rename_all = "lowercase")]
pub enum Channel {
    Alpha,
    Beta,
    Stable,
}

pub const ALL: [Channel; 3] = [Channel::Alpha, Channel::Beta, Channel::Stable];

/// A channel with no release for this long counts as one that may have stopped.
const STALE_AFTER: i64 = 90 * 24 * 60 * 60;

impl Channel {
    pub fn name(self) -> &'static str {
        match self {
            Channel::Alpha => "alpha",
            Channel::Beta => "beta",
            Channel::Stable => "stable",
        }
    }

    pub fn parse(name: &str) -> Option<Channel> {
        ALL.into_iter().find(|c| c.name() == name)
    }

    /// The channel a build came from, which a new installation starts on.
    pub fn of(version: &Version) -> Channel {
        match version.pre.as_str().split('.').next() {
            Some("") | None => Channel::Stable,
            Some("beta") | Some("rc") => Channel::Beta,
            _ => Channel::Alpha,
        }
    }
}

#[derive(Clone, Debug)]
pub struct Release {
    pub version: Version,
    /// When it was published, in seconds since 1970.
    pub published: Option<i64>,
    /// Its manifest says the channel gets no more releases.
    pub retired: bool,
}

/// What asking for one channel's manifest gave.
#[derive(Clone, Debug)]
pub enum Answer {
    Found(Release),
    /// There is no manifest, or none with a build for this computer.
    Empty,
    Failed(String),
}

#[derive(Debug, Default, PartialEq)]
pub struct Decision {
    /// The channel whose release should be offered as the update.
    pub update: Option<Channel>,
    /// A less stable channel with something newer, when the chosen one seems to have stopped. Taking it means switching
    /// channels, so it is only ever suggested.
    pub switch_to: Option<Channel>,
    /// The newest version in the accepted channels, whether or not it is newer than ours.
    pub latest: Option<Version>,
}

fn newest<'a>(answers: &'a [(Channel, Answer)], accept: impl Fn(Channel) -> bool + 'a) -> Option<(Channel, &'a Release)> {
    answers
        .iter()
        .filter(|(channel, _)| accept(*channel))
        .filter_map(|(channel, answer)| match answer {
            Answer::Found(release) => Some((*channel, release)),
            _ => None,
        })
        // The same version in two channels counts as the more stable one's.
        .max_by(|a, b| a.1.version.cmp(&b.1.version).then(a.0.cmp(&b.0)))
}

/// The chosen channel and every more stable one are accepted, and the highest version among them wins, so a channel that
/// stops being published is overtaken by the others without anyone doing anything.
pub fn decide(current: &Version, chosen: Channel, answers: &[(Channel, Answer)], now: i64) -> Result<Decision, String> {
    let best = newest(answers, |c| c >= chosen);
    let latest = best.map(|(_, r)| r.version.clone());
    if let Some((channel, release)) = best {
        if release.version > *current {
            return Ok(Decision { update: Some(channel), switch_to: None, latest });
        }
    }
    // "Up to date" is only true if every accepted channel answered.
    let failed = answers.iter().find_map(|(channel, answer)| match answer {
        Answer::Failed(why) if *channel >= chosen => Some(format!("Could not check the {} channel: {why}", channel.name())),
        _ => None,
    });
    if let Some(why) = failed {
        return Err(why);
    }
    let stopped = match answers.iter().find(|(c, _)| *c == chosen) {
        Some((_, Answer::Found(r))) => r.retired || r.published.is_some_and(|then| now - then > STALE_AFTER),
        Some((_, Answer::Empty)) => true,
        _ => false,
    };
    let switch_to = newest(answers, |c| c < chosen)
        .filter(|(_, r)| stopped && !r.retired && r.version > *current)
        .map(|(c, _)| c);
    Ok(Decision { update: None, switch_to, latest })
}

#[cfg(test)]
mod tests {
    use super::*;
    use Channel::{Alpha, Beta, Stable};

    const NOW: i64 = 1_800_000_000;

    fn v(text: &str) -> Version {
        Version::parse(text).unwrap()
    }

    fn found(version: &str, days_old: i64) -> Answer {
        Answer::Found(Release { version: v(version), published: Some(NOW - days_old * 86400), retired: false })
    }

    fn retired(version: &str) -> Answer {
        Answer::Found(Release { version: v(version), published: Some(NOW), retired: true })
    }

    fn run(current: &str, chosen: Channel, alpha: Answer, beta: Answer, stable: Answer) -> Result<Decision, String> {
        decide(&v(current), chosen, &[(Alpha, alpha), (Beta, beta), (Stable, stable)], NOW)
    }

    #[test]
    fn a_build_starts_on_its_own_channel() {
        assert_eq!(Channel::of(&v("0.1.0-alpha.7")), Alpha);
        assert_eq!(Channel::of(&v("0.1.0-beta.7")), Beta);
        assert_eq!(Channel::of(&v("0.1.0")), Stable);
    }

    #[test]
    fn alpha_takes_its_own_newer_build() {
        let d = run("0.2.0-alpha.1", Alpha, found("0.2.0-alpha.2", 1), found("0.1.0-beta.9", 1), found("0.1.0", 1)).unwrap();
        assert_eq!(d.update, Some(Alpha));
    }

    #[test]
    fn a_stopped_alpha_is_overtaken_by_beta_or_stable() {
        let d = run("0.1.0-alpha.5", Alpha, found("0.1.0-alpha.5", 200), found("0.1.0-beta.6", 1), Answer::Empty).unwrap();
        assert_eq!(d.update, Some(Beta));
        let d = run("0.1.0-alpha.5", Alpha, Answer::Empty, found("0.1.0-beta.6", 200), found("0.1.0", 1)).unwrap();
        assert_eq!(d.update, Some(Stable));
    }

    #[test]
    fn beta_never_takes_alpha_by_itself() {
        let d = run("0.1.0-beta.1", Beta, found("0.3.0-alpha.9", 1), found("0.1.0-beta.1", 1), Answer::Empty).unwrap();
        assert_eq!(d, Decision { update: None, switch_to: None, latest: Some(v("0.1.0-beta.1")) });
    }

    #[test]
    fn a_stable_channel_that_stopped_suggests_the_newest_other() {
        for stable in [found("0.1.0", 91), retired("0.1.0")] {
            let d = run("0.1.0", Stable, found("0.2.0-alpha.3", 1), found("0.2.0-beta.4", 1), stable).unwrap();
            assert_eq!((d.update, d.switch_to), (None, Some(Beta)));
        }
        let d = run("0.1.0", Stable, found("0.2.0-alpha.3", 1), Answer::Empty, found("0.1.0", 89)).unwrap();
        assert_eq!(d.switch_to, None);
    }

    #[test]
    fn a_channel_with_no_release_yet_suggests_another() {
        let d = run("0.1.0-alpha.1", Stable, found("0.1.0-alpha.2", 1), Answer::Empty, Answer::Empty).unwrap();
        assert_eq!(d, Decision { update: None, switch_to: Some(Alpha), latest: None });
    }

    #[test]
    fn a_more_stable_channel_does_not_downgrade() {
        let d = run("0.2.0-alpha.5", Stable, Answer::Empty, Answer::Empty, found("0.1.0", 1)).unwrap();
        assert_eq!(d, Decision { update: None, switch_to: None, latest: Some(v("0.1.0")) });
    }

    #[test]
    fn a_failed_check_is_not_up_to_date() {
        let failed = || Answer::Failed("offline".into());
        assert!(run("0.1.0", Stable, failed(), failed(), failed()).is_err());
        assert!(run("0.1.0-alpha.1", Alpha, found("0.1.0-alpha.1", 1), failed(), Answer::Empty).is_err());
        // Something newer elsewhere is still taken, and a failure in a channel we do not accept does not matter.
        assert_eq!(run("0.1.0-alpha.1", Alpha, failed(), found("0.1.0-beta.2", 1), Answer::Empty).unwrap().update, Some(Beta));
        assert!(run("0.1.0", Stable, failed(), failed(), found("0.1.0", 1)).is_ok());
    }
}
