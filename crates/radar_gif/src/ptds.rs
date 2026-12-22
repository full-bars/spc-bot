//! PTDS: an experimental 0-100 score for tornadic debris signatures.
//!
//! Debris is found first and rotation is checked second. Contiguous patches of
//! high reflectivity and low correlation coefficient (CC) are extracted from each
//! low-level dual-pol sweep, then each patch is judged on its size, its CC,
//! reflectivity and ZDR, whether the echo around it is ordinary precipitation, and
//! whether the Doppler sweep taken with it shows a couplet at the same place. A
//! patch with no couplet scores 0: hail, clutter, birds and melting snow all lower
//! CC on their own.
//!
//! The mesocyclone detector is deliberately not used to choose where to look. It
//! needs a circulation 3 km deep, and its lowest eight tilts do not reach that
//! height near the radar, so it misses the close tornadoes that show debris best.
//!
//! The score is a heuristic index, not a calibrated probability.
//!
//! Lighter debris is carried downwind and falls out far from the tornado, where there
//! is no couplet. That is reported apart from the score, see [`find_fallout`].
//!
//! Background: Van Den Broeke 2014 (AMS 94th Annual Meeting, paper 835), which also
//! quotes the criteria of Ryzhkov et al. 2005; Wang et al. 2020 (AMS Severe Local
//! Storms Symposium, paper 925) for the fallout.

use chrono::{DateTime, Duration, Utc};
use radar_core::{
    beam_height_above_radar_m, ElevationCut, GateRange, MomentGrid, MomentStorage, MomentType,
    RadarVolume,
};
use render2d::{
    azimuthal_shear_grid_from_dealiased, dealias_velocity_grid, dealias_velocity_grid_pyart_region,
};

/// Score from which a patch is reported as a possible debris signature.
pub const REPORT_SCORE: f32 = 40.0;

/// Highest score a patch seen in a single sweep can keep.
const UNCONFIRMED_CAP: f32 = 60.0;
const CONFIRMING_SCORE: f32 = 25.0;
const FAINT_SCORE: f32 = 5.0;
const MAX_STORM_SPEED_KM_S: f32 = 0.035;
/// A confirmed patch this strong can be the source of debris fallout.
const FALLOUT_SOURCE_SCORE: f32 = 70.0;
const FALLOUT_DISTANCE_KM: (f32, f32) = (8.0, 80.0);
const PLUME_MIN_REFLECTIVITY_DBZ: f32 = 10.0;
const PLUME_MAX_REFLECTIVITY_DBZ: f32 = 40.0;
const PLUME_MAX_ZDR_DB: f32 = 2.5;
const PLUME_MIN_AREA_KM2: f32 = 40.0;
const MIN_REFLECTIVITY_DBZ: f32 = 30.0;
const MAX_CC: f32 = 0.85;
const MIN_RANGE_M: f32 = 3_000.0;
/// Beyond this the lowest beam is about 2 km up, above most lofted debris.
const MAX_RANGE_M: f32 = 130_000.0;
/// Speckle filter: qualifying gates needed in each 3x3 block, itself included.
const MIN_BLOCK_GATES: usize = 4;
const MIN_PATCH_GATES: usize = 4;
/// Radius around a patch centre searched for a couplet, and for debris aloft.
const COUPLET_RADIUS_KM: f32 = 2.0;
const REVERSED_WEIGHT: f32 = 0.7;
const WIDTH_RADIUS_KM: f32 = 1.0;
const SURROUNDINGS_KM: (f32, f32) = (3.0, 8.0);
/// Debris is expected on the next tilt only while that tilt is still low.
const UPPER_TILT_MAX_RANGE_KM: f32 = 70.0;

/// A debris candidate and everything its score depends on.
#[derive(Clone, Debug)]
pub struct DebrisPatch {
    pub score: f32,
    pub azimuth_deg: f32,
    pub range_km: f32,
    pub beam_height_km: f32,
    pub area_km2: f32,
    /// Median CC of the patch.
    pub cc: f32,
    /// 90th percentile reflectivity of the patch.
    pub reflectivity_dbz: f32,
    pub zdr_db: Option<f32>,
    pub couplet: Option<Couplet>,
    pub spectrum_width_mps: Option<f32>,
    /// Median CC of the echo around the patch.
    pub surrounding_cc: Option<f32>,
    /// The next tilt has echo over the patch but no debris-like gate in it.
    pub absent_aloft: bool,
    /// Another sweep within a few minutes shows debris where this could have moved.
    pub confirmed: bool,
    /// Same spot in scan after scan: a wind farm or tower, not a moving storm.
    pub stationary: bool,
    /// (radial index, gate) members on the sweep's reflectivity grid.
    pub gates: Vec<(usize, usize)>,
}

/// Velocity difference across a patch and the azimuthal shear inside it.
#[derive(Clone, Copy, Debug)]
pub struct Couplet {
    pub delta_v_mps: f32,
    /// 95th percentile near the patch (10^-3 /s).
    pub shear: f32,
    /// Reads anticyclonic: a rare anticyclonic tornado, or more often a cyclonic
    /// couplet whose fast side exceeds the Nyquist velocity and stayed folded.
    pub reversed: bool,
}

impl Couplet {
    fn strength(&self) -> f32 {
        let strength = (ramp(self.delta_v_mps, 12.0, 35.0) * ramp(self.shear, 6.0, 18.0)).sqrt();
        if self.reversed {
            REVERSED_WEIGHT * strength
        } else {
            strength
        }
    }

    /// `left` and `right` are velocities either side of the patch as seen from the
    /// radar, `shear` the azimuthal shear around it.
    fn measure(left: &mut [f32], right: &mut [f32], shear: &mut [f32]) -> Option<Self> {
        let cyclonic = Self {
            delta_v_mps: percentile(right, 0.9)? - percentile(left, 0.1)?,
            shear: percentile(shear, 0.95)?,
            reversed: false,
        };
        let reversed = Self {
            delta_v_mps: percentile(left, 0.9)? - percentile(right, 0.1)?,
            shear: -percentile(shear, 0.05)?,
            reversed: true,
        };
        Some(if reversed.strength() > cyclonic.strength() {
            reversed
        } else {
            cyclonic
        })
    }
}

impl DebrisPatch {
    /// Position in km east and north of the radar.
    pub fn position_km(&self) -> (f32, f32) {
        position_km(self.azimuth_deg, self.range_km)
    }

    pub fn distance_km(&self, other: &DebrisPatch) -> f32 {
        let (a, b) = (self.position_km(), other.position_km());
        (a.0 - b.0).hypot(a.1 - b.1)
    }

    fn compute_score(&self) -> f32 {
        let rotation = self.couplet.map_or(0.0, |couplet| couplet.strength());
        let debris = (ramp(self.cc, 0.85, 0.75)
            * ramp(self.area_km2, 0.3, 2.0)
            * ramp(self.reflectivity_dbz, 35.0, 45.0))
        .sqrt();
        // Debris tumbles, so ZDR sits near 0 dB. Insects and big drops run high.
        let zdr = self
            .zdr_db
            .map_or(0.65, |zdr| 0.3 + 0.7 * ramp(zdr, 4.0, 1.5));
        // Low CC everywhere means clutter, birds, melting snow or weak signal.
        let contrast = self
            .surrounding_cc
            .map_or(0.5, |cc| 0.3 + 0.7 * ramp(cc, 0.85, 0.95));
        // A blob far larger than any debris cloud is not one.
        let oversize = 1.0 - 0.7 * ramp(self.area_km2, 50.0, 100.0);
        // Small patches with a narrow spectrum are usually ground targets.
        let ground_target = self.spectrum_width_mps.map_or(1.0, |width| {
            0.5 + 0.5 * ramp(width, 2.0, 4.0).max(ramp(self.area_km2, 1.0, 2.0))
        });
        let aloft = if self.absent_aloft { 0.5 } else { 1.0 };
        100.0 * debris * rotation * zdr * contrast * oversize * ground_target * aloft
    }
}

/// Linear 0-1 ramp from `zero` to `one`; `one` may be the smaller value.
fn ramp(value: f32, zero: f32, one: f32) -> f32 {
    ((value - zero) / (one - zero)).clamp(0.0, 1.0)
}

/// Debris search of one low-level dual-pol sweep.
pub struct SweepDebris {
    pub cut_index: usize,
    pub time: DateTime<Utc>,
    /// Highest score first.
    pub patches: Vec<DebrisPatch>,
    /// Broad areas of light, low-CC echo, which may be debris falling out.
    pub plumes: Vec<Plume>,
}

impl SweepDebris {
    /// Highest patch score, 0 when nothing was found.
    pub fn score(&self) -> f32 {
        self.patches.first().map_or(0.0, |patch| patch.score)
    }
}

/// A broad area of light echo with low CC.
#[derive(Clone, Debug)]
pub struct Plume {
    pub azimuth_deg: f32,
    pub range_km: f32,
    pub area_km2: f32,
}

/// A plume that appeared downwind of a strong debris signature.
#[derive(Clone, Debug)]
pub struct Fallout {
    pub first_seen: DateTime<Utc>,
    pub last_seen: DateTime<Utc>,
    /// The latest sighting.
    pub plume: Plume,
}

pub enum VolumeDebris {
    /// One entry per low-level sweep, in scan order.
    Scored(Vec<SweepDebris>),
    /// No sweep carries both reflectivity and CC (all TDWRs, or a partial volume).
    NoDualPol,
    /// Dual-pol data, but no Doppler sweep to go with it yet.
    NoVelocity,
}

/// Median antenna elevation of a sweep. `ElevationCut::elevation_deg` is the first
/// radial's, taken while the antenna is still settling: repeats of the 0.5 degree
/// sweep report anything from 0.27 to 0.70.
pub fn sweep_elevation_deg(cut: &ElevationCut) -> f32 {
    let mut elevations: Vec<f32> = cut.radials.iter().map(|r| r.elevation_deg).collect();
    percentile(&mut elevations, 0.5).unwrap_or(cut.elevation_deg)
}

/// Scan time of a sweep. Radial offsets are milliseconds since UTC midnight.
fn sweep_time(volume: &RadarVolume, cut_index: usize) -> DateTime<Utc> {
    let start = volume.volume_time;
    let midnight = start
        .date_naive()
        .and_time(chrono::NaiveTime::MIN)
        .and_utc();
    volume.cuts[cut_index]
        .radials
        .first()
        .map(|r| midnight + Duration::milliseconds(i64::from(r.time_offset_ms)))
        .map(|t| {
            if t < start - Duration::hours(12) {
                t + Duration::days(1)
            } else {
                t
            }
        })
        .filter(|t| (*t - start).abs() <= Duration::minutes(30))
        .unwrap_or(start)
}

/// Search every repeat of the lowest sweep. Radars rescan it up to four times per
/// volume when tornadoes are likely, minutes and several km of storm motion apart.
pub fn analyze_volume(volume: &RadarVolume) -> VolumeDebris {
    let elevations: Vec<f32> = volume.cuts.iter().map(sweep_elevation_deg).collect();
    let has = |index: usize, moment: MomentType| volume.cuts[index].moments.contains_key(&moment);
    let dual_pol: Vec<usize> = (0..volume.cuts.len())
        .filter(|&i| has(i, MomentType::Reflectivity) && has(i, MomentType::CorrelationCoefficient))
        .collect();
    let Some(lowest) = dual_pol
        .iter()
        .map(|&i| elevations[i])
        .min_by(f32::total_cmp)
    else {
        return VolumeDebris::NoDualPol;
    };

    let mut sweeps = Vec::new();
    for &index in dual_pol.iter().filter(|&&i| elevations[i] <= lowest + 0.2) {
        // Split cuts send dual-pol first and velocity straight after it.
        let doppler = (0..volume.cuts.len())
            .filter(|&i| {
                has(i, MomentType::Velocity) && (elevations[i] - elevations[index]).abs() <= 0.25
            })
            .min_by_key(|&i| (i.abs_diff(index), i < index));
        let Some(doppler) = doppler else {
            continue;
        };
        let upper = dual_pol
            .iter()
            .copied()
            .filter(|&i| (0.25..=1.0).contains(&(elevations[i] - elevations[index])))
            .min_by_key(|&i| i.abs_diff(index));
        sweeps.push(SweepDebris {
            cut_index: index,
            time: sweep_time(volume, index),
            plumes: low_cc_plumes(&volume.cuts[index]),
            patches: analyze_sweep(
                &volume.cuts[index],
                elevations[index],
                &volume.cuts[doppler],
                upper.map(|i| &volume.cuts[i]),
            ),
        });
    }
    if sweeps.is_empty() {
        VolumeDebris::NoVelocity
    } else {
        VolumeDebris::Scored(sweeps)
    }
}

fn analyze_sweep(
    cut: &ElevationCut,
    elevation_deg: f32,
    doppler: &ElevationCut,
    upper: Option<&ElevationCut>,
) -> Vec<DebrisPatch> {
    let (Some(reflectivity), Some(cc)) = (
        Sampler::new(cut, &MomentType::Reflectivity),
        Sampler::new(cut, &MomentType::CorrelationCoefficient),
    ) else {
        return Vec::new();
    };
    let candidates = candidate_patches(cut, &reflectivity, &cc);
    if candidates.is_empty() {
        return Vec::new();
    }

    let zdr = Sampler::new(cut, &MomentType::DifferentialReflectivity);
    let raw_velocity = doppler.moments.get(&MomentType::Velocity);
    let velocity = raw_velocity.map(|grid| dealias_velocity_grid(doppler, grid));
    let couplet_near = |center, velocity: Option<&MomentGrid>, shear: Option<&MomentGrid>| {
        let velocity = Sampler::from_grid(doppler, velocity?);
        let shear = Sampler::from_grid(doppler, shear?);
        let (mut left, mut right, mut shears) = (Vec::new(), Vec::new(), Vec::new());
        for_each_near(
            doppler,
            center,
            COUPLET_RADIUS_KM,
            |radial, range_m, across, _| {
                shears.extend(shear.at(radial, range_m));
                if let Some(v) = velocity.at(radial, range_m) {
                    if across < 0.0 {
                        left.push(v)
                    } else {
                        right.push(v)
                    }
                }
            },
        );
        Couplet::measure(&mut left, &mut right, &mut shears)
    };
    let shear = velocity
        .as_ref()
        .map(|grid| azimuthal_shear_grid_from_dealiased(doppler, grid));
    let width = Sampler::new(doppler, &MomentType::SpectrumWidth);
    let upper = upper.and_then(|cut| {
        Some((
            cut,
            Sampler::new(cut, &MomentType::Reflectivity)?,
            Sampler::new(cut, &MomentType::CorrelationCoefficient)?,
        ))
    });

    let mut patches: Vec<DebrisPatch> = candidates
        .into_iter()
        .map(|gates| {
            let (mut dbz, mut rho, mut zdrs) = (Vec::new(), Vec::new(), Vec::new());
            for &(radial, gate) in &gates {
                let range_m = gate_range_m(&reflectivity.grid.gate_range, gate);
                dbz.extend(reflectivity.at(radial, range_m));
                rho.extend(cc.at(radial, range_m));
                zdrs.extend(zdr.as_ref().and_then(|z| z.at(radial, range_m)));
            }
            let shape = Shape::of(cut, reflectivity.grid, &gates);
            let (center, range_km) = (shape.center, shape.range_km());

            let (mut widths, mut surroundings) = (Vec::new(), Vec::new());
            for_each_near(doppler, center, WIDTH_RADIUS_KM, |radial, range_m, _, _| {
                widths.extend(width.as_ref().and_then(|s| s.at(radial, range_m)));
            });
            for_each_near(
                cut,
                center,
                SURROUNDINGS_KM.1,
                |radial, range_m, across, along| {
                    if across.hypot(along) >= SURROUNDINGS_KM.0
                        && reflectivity.at(radial, range_m).is_some_and(|z| z >= 20.0)
                    {
                        surroundings.extend(cc.at(radial, range_m));
                    }
                },
            );
            let mut absent_aloft = false;
            if let Some((upper_cut, z, rho)) = upper
                .as_ref()
                .filter(|_| range_km <= UPPER_TILT_MAX_RANGE_KM)
            {
                let (mut echo, mut debris) = (0, 0);
                for_each_near(
                    upper_cut,
                    center,
                    COUPLET_RADIUS_KM,
                    |radial, range_m, _, _| {
                        if let (Some(z), Some(rho)) =
                            (z.at(radial, range_m), rho.at(radial, range_m))
                        {
                            if z >= MIN_REFLECTIVITY_DBZ {
                                echo += 1;
                                debris += usize::from(rho < MAX_CC);
                            }
                        }
                    },
                );
                absent_aloft = echo > 0 && debris == 0;
            }

            let mut patch = DebrisPatch {
                score: 0.0,
                azimuth_deg: shape.azimuth_deg(),
                range_km,
                beam_height_km: (beam_height_above_radar_m(
                    f64::from(range_km) * 1000.0,
                    f64::from(elevation_deg),
                ) / 1000.0) as f32,
                area_km2: shape.area_km2,
                cc: percentile(&mut rho, 0.5).unwrap_or(1.0),
                reflectivity_dbz: percentile(&mut dbz, 0.9).unwrap_or(0.0),
                zdr_db: percentile(&mut zdrs, 0.5),
                couplet: couplet_near(center, velocity.as_ref(), shear.as_ref()),
                spectrum_width_mps: percentile(&mut widths, 0.5),
                surrounding_cc: percentile(&mut surroundings, 0.5),
                absent_aloft,
                confirmed: false,
                stationary: false,
                gates,
            };
            patch.score = patch.compute_score();
            patch
        })
        .collect();

    // A couplet faster than the Nyquist velocity can be unfolded inside out. Ask a
    // second algorithm, and believe it if it finds a stronger cyclonic couplet.
    let misread = |p: &DebrisPatch| p.score > 0.0 && p.couplet.is_some_and(|c| c.reversed);
    if let Some(grid) = raw_velocity.filter(|_| patches.iter().any(misread)) {
        let velocity = dealias_velocity_grid_pyart_region(doppler, grid);
        let shear = azimuthal_shear_grid_from_dealiased(doppler, &velocity);
        for patch in patches.iter_mut().filter(|p| misread(p)) {
            let second = couplet_near(patch.position_km(), Some(&velocity), Some(&shear));
            let first = patch.couplet.map_or(0.0, |c| c.strength());
            if second.is_some_and(|c| !c.reversed && c.strength() > first) {
                patch.couplet = second;
                patch.score = patch.compute_score();
            }
        }
    }
    patches.sort_by(|a, b| b.score.total_cmp(&a.score));
    patches
}

/// Compare sweeps across the whole loop: debris moves with its storm and lasts for
/// minutes, noise appears once, and wind farms never move.
pub fn link_sweeps(sweeps: &mut [SweepDebris]) {
    let mut verdicts = Vec::new();
    for (s, sweep) in sweeps.iter().enumerate() {
        for (p, patch) in sweep
            .patches
            .iter()
            .enumerate()
            .filter(|(_, p)| p.score >= FAINT_SCORE)
        {
            let (mut confirmed, mut same_spot) = (false, vec![sweep.time]);
            for (_, other) in sweeps.iter().enumerate().filter(|(o, _)| *o != s) {
                let gap = (other.time - sweep.time).abs();
                let nearest = |min_score: f32| {
                    other
                        .patches
                        .iter()
                        .filter(|o| o.score >= min_score)
                        .map(|o| o.distance_km(patch))
                        .min_by(f32::total_cmp)
                };
                let reach_km = 1.5 + MAX_STORM_SPEED_KM_S * gap.num_seconds() as f32;
                confirmed |= gap <= Duration::minutes(7)
                    && nearest(CONFIRMING_SCORE).is_some_and(|d| d <= reach_km);
                if nearest(FAINT_SCORE).is_some_and(|d| d <= 1.5) {
                    same_spot.push(other.time);
                }
            }
            let span = same_spot.iter().max().zip(same_spot.iter().min());
            let stationary = same_spot.len() >= 3
                && span.is_some_and(|(last, first)| *last - *first >= Duration::minutes(14));
            verdicts.push((s, p, confirmed, stationary));
        }
    }
    for (s, p, confirmed, stationary) in verdicts {
        let patch = &mut sweeps[s].patches[p];
        patch.confirmed = confirmed;
        patch.stationary = stationary;
        if stationary {
            patch.score *= 0.25;
        } else if !confirmed {
            patch.score = patch.score.min(UNCONFIRMED_CAP);
        }
    }
    for sweep in sweeps {
        sweep.patches.sort_by(|a, b| b.score.total_cmp(&a.score));
    }
}

/// Contiguous groups of (radial, gate) with high reflectivity and low CC.
fn candidate_patches(
    cut: &ElevationCut,
    reflectivity: &Sampler,
    cc: &Sampler,
) -> Vec<Vec<(usize, usize)>> {
    let mut patches = low_cc_groups(
        cut,
        reflectivity,
        cc,
        MIN_REFLECTIVITY_DBZ,
        1,
        MIN_BLOCK_GATES,
    );
    patches.retain(|patch| patch.len() >= MIN_PATCH_GATES);
    patches
}

/// Broad low-CC areas too weak to be debris at a tornado. Insects are left out by
/// their high ZDR, hail and heavy rain by reflectivity.
fn low_cc_plumes(cut: &ElevationCut) -> Vec<Plume> {
    let (Some(reflectivity), Some(cc), Some(zdr)) = (
        Sampler::new(cut, &MomentType::Reflectivity),
        Sampler::new(cut, &MomentType::CorrelationCoefficient),
        Sampler::new(cut, &MomentType::DifferentialReflectivity),
    ) else {
        return Vec::new();
    };
    // Most of each 5x5 block must qualify: fallout is solid, weak-echo noise is not.
    low_cc_groups(cut, &reflectivity, &cc, PLUME_MIN_REFLECTIVITY_DBZ, 2, 13)
        .iter()
        .filter_map(|gates| {
            let shape = Shape::of(cut, reflectivity.grid, gates);
            if shape.area_km2 < PLUME_MIN_AREA_KM2 {
                return None;
            }
            let median = |moment: &Sampler| {
                let mut values: Vec<f32> = gates
                    .iter()
                    .filter_map(|&(radial, gate)| {
                        moment.at(radial, gate_range_m(&reflectivity.grid.gate_range, gate))
                    })
                    .collect();
                percentile(&mut values, 0.5)
            };
            let plausible = median(&reflectivity)? <= PLUME_MAX_REFLECTIVITY_DBZ
                && median(&zdr)?.abs() <= PLUME_MAX_ZDR_DB;
            plausible.then(|| Plume {
                azimuth_deg: shape.azimuth_deg(),
                range_km: shape.range_km(),
                area_km2: shape.area_km2,
            })
        })
        .collect()
}

/// Debris falling out downwind of a strong, confirmed signature. Call after
/// [`link_sweeps`]. Only a plume that forms during the loop counts: one already there
/// may be birds, melting snow or an earlier storm's debris, and cannot be told apart.
pub fn find_fallout(sweeps: &[SweepDebris]) -> Option<Fallout> {
    let mut sources: Vec<&DebrisPatch> = Vec::new();
    let mut before = 0.0_f32;
    let mut fallout: Option<Fallout> = None;
    for sweep in sweeps {
        let source_distance = |plume: &Plume| {
            let plume = position_km(plume.azimuth_deg, plume.range_km);
            sources
                .iter()
                .map(|p| {
                    let source = p.position_km();
                    (plume.0 - source.0).hypot(plume.1 - source.1)
                })
                .min_by(f32::total_cmp)
        };
        let largest = sweep
            .plumes
            .iter()
            .max_by(|a, b| a.area_km2.total_cmp(&b.area_km2));
        let near_source = sweep
            .plumes
            .iter()
            .filter(|plume| {
                source_distance(plume)
                    .is_some_and(|d| (FALLOUT_DISTANCE_KM.0..=FALLOUT_DISTANCE_KM.1).contains(&d))
            })
            .max_by(|a, b| a.area_km2.total_cmp(&b.area_km2));
        if sources.is_empty() {
            before = before.max(largest.map_or(0.0, |plume| plume.area_km2));
        } else if let Some(plume) = near_source.filter(|plume| plume.area_km2 > 2.0 * before) {
            let first_seen = fallout.as_ref().map_or(sweep.time, |f| f.first_seen);
            fallout = Some(Fallout {
                first_seen,
                last_seen: sweep.time,
                plume: plume.clone(),
            });
        }
        sources.extend(
            sweep
                .patches
                .iter()
                .filter(|p| p.confirmed && p.score >= FALLOUT_SOURCE_SCORE),
        );
    }
    // One sweep is not enough to call it.
    fallout.filter(|f| f.last_seen > f.first_seen)
}

/// Contiguous groups of (radial, gate) at or above `min_dbz` with low CC, keeping only
/// gates with `min_block` such gates in the surrounding block of `reach` either way.
fn low_cc_groups(
    cut: &ElevationCut,
    reflectivity: &Sampler,
    cc: &Sampler,
    min_dbz: f32,
    reach: usize,
    min_block: usize,
) -> Vec<Vec<(usize, usize)>> {
    let geometry = &reflectivity.grid.gate_range;
    let last_gate =
        (MAX_RANGE_M - geometry.first_gate_m as f32) / geometry.gate_spacing_m.max(1) as f32;
    let gates = (last_gate.max(0.0) as usize).min(geometry.gate_count);
    let mut order: Vec<usize> = (0..cut.radials.len()).collect();
    order.sort_by(|&a, &b| {
        cut.radials[a]
            .azimuth_deg
            .total_cmp(&cut.radials[b].azimuth_deg)
    });
    let rows = order.len();
    if rows <= 2 * reach || gates == 0 {
        return Vec::new();
    }
    // Rows on either side, unless a partial sweep leaves a gap there.
    let max_gap = (reach as f32 + 1.5) * azimuth_step_deg(cut);
    let neighbours: Vec<Vec<usize>> = (0..rows)
        .map(|row| {
            (0..=2 * reach)
                .map(|offset| (row + rows + offset - reach) % rows)
                .filter(|&other| {
                    let delta =
                        cut.radials[order[row]].azimuth_deg - cut.radials[order[other]].azimuth_deg;
                    let delta = delta.rem_euclid(360.0);
                    delta.min(360.0 - delta) <= max_gap
                })
                .collect()
        })
        .collect();

    let mut raw = vec![false; rows * gates];
    for (row, &radial) in order.iter().enumerate() {
        for gate in 0..gates {
            let range_m = gate_range_m(geometry, gate);
            raw[row * gates + gate] = range_m >= MIN_RANGE_M
                && reflectivity
                    .at(radial, range_m)
                    .is_some_and(|z| z >= min_dbz)
                && cc.at(radial, range_m).is_some_and(|rho| rho < MAX_CC);
        }
    }
    let block = |cell: usize| {
        let (row, gate) = (cell / gates, cell % gates);
        neighbours[row].iter().flat_map(move |&other| {
            (gate.saturating_sub(reach)..=(gate + reach).min(gates - 1))
                .map(move |g| other * gates + g)
        })
    };
    let mask: Vec<bool> = (0..raw.len())
        .map(|cell| raw[cell] && block(cell).filter(|&c| raw[c]).count() >= min_block)
        .collect();

    let mut seen = vec![false; mask.len()];
    let mut groups = Vec::new();
    for start in 0..mask.len() {
        if !mask[start] || seen[start] {
            continue;
        }
        seen[start] = true;
        let mut stack = vec![start];
        let mut group = Vec::new();
        while let Some(cell) = stack.pop() {
            group.push((order[cell / gates], cell % gates));
            for next in block(cell) {
                if mask[next] && !seen[next] {
                    seen[next] = true;
                    stack.push(next);
                }
            }
        }
        groups.push(group);
    }
    groups
}

/// Centre and size of a group of gates.
struct Shape {
    center: (f32, f32),
    area_km2: f32,
}

impl Shape {
    fn of(cut: &ElevationCut, grid: &MomentGrid, gates: &[(usize, usize)]) -> Self {
        let gate_area =
            azimuth_step_deg(cut).to_radians() * grid.gate_range.gate_spacing_m as f32 / 1000.0;
        let (mut east, mut north, mut area_km2) = (0.0, 0.0, 0.0);
        for &(radial, gate) in gates {
            let range_km = gate_range_m(&grid.gate_range, gate) / 1000.0;
            let (x, y) = position_km(cut.radials[radial].azimuth_deg, range_km);
            east += x;
            north += y;
            area_km2 += range_km * gate_area;
        }
        let count = gates.len().max(1) as f32;
        Self {
            center: (east / count, north / count),
            area_km2,
        }
    }

    fn azimuth_deg(&self) -> f32 {
        self.center
            .0
            .atan2(self.center.1)
            .to_degrees()
            .rem_euclid(360.0)
    }

    fn range_km(&self) -> f32 {
        self.center.0.hypot(self.center.1)
    }
}

/// Km east and north of the radar.
fn position_km(azimuth_deg: f32, range_km: f32) -> (f32, f32) {
    let (sin, cos) = azimuth_deg.to_radians().sin_cos();
    (range_km * sin, range_km * cos)
}

/// Looks up a moment by radial index and slant range, so grids with different row
/// orders or gate layouts line up.
struct Sampler<'a> {
    grid: &'a MomentGrid,
    row_by_radial: Vec<Option<usize>>,
}

impl<'a> Sampler<'a> {
    fn new(cut: &'a ElevationCut, moment: &MomentType) -> Option<Self> {
        Some(Self::from_grid(cut, cut.moments.get(moment)?))
    }

    fn from_grid(cut: &ElevationCut, grid: &'a MomentGrid) -> Self {
        let mut row_by_radial = vec![None; cut.radials.len()];
        for (row, &radial) in grid.radial_indices.iter().enumerate() {
            if let Some(slot) = row_by_radial.get_mut(radial) {
                *slot = Some(row);
            }
        }
        Self {
            grid,
            row_by_radial,
        }
    }

    fn at(&self, radial: usize, range_m: f32) -> Option<f32> {
        let row = (*self.row_by_radial.get(radial)?)?;
        let geometry = &self.grid.gate_range;
        let gate = (range_m - geometry.first_gate_m as f32) / geometry.gate_spacing_m as f32;
        if !gate.is_finite() || gate < -0.5 {
            return None;
        }
        self.grid
            .scaled_value(row, gate.round() as usize)
            .filter(|value| value.is_finite())
    }
}

/// Visit points 250 m apart on every radial within `radius_km` of `center`, as
/// (radial index, slant range in m, km clockwise of centre, km beyond centre).
fn for_each_near(
    cut: &ElevationCut,
    center: (f32, f32),
    radius_km: f32,
    mut visit: impl FnMut(usize, f32, f32, f32),
) {
    const STEP_KM: f32 = 0.25;
    for (index, radial) in cut.radials.iter().enumerate() {
        let (sin, cos) = radial.azimuth_deg.to_radians().sin_cos();
        let middle = center.0 * sin + center.1 * cos;
        let across = center.1 * sin - center.0 * cos;
        if middle < 0.0 || across.abs() > radius_km {
            continue;
        }
        let half = (radius_km * radius_km - across * across).sqrt();
        let mut range = ((middle - half) / STEP_KM).ceil() * STEP_KM;
        while range <= middle + half {
            if range > 0.0 {
                visit(index, range * 1000.0, across, range - middle);
            }
            range += STEP_KM;
        }
    }
}

fn gate_range_m(geometry: &GateRange, gate: usize) -> f32 {
    geometry.first_gate_m as f32 + gate as f32 * geometry.gate_spacing_m as f32
}

/// Typical azimuth spacing, robust to the missing wedge of a partial sweep.
fn azimuth_step_deg(cut: &ElevationCut) -> f32 {
    let mut azimuths: Vec<f32> = cut
        .radials
        .iter()
        .map(|r| r.azimuth_deg.rem_euclid(360.0))
        .collect();
    azimuths.sort_by(f32::total_cmp);
    let mut steps: Vec<f32> = azimuths.windows(2).map(|pair| pair[1] - pair[0]).collect();
    percentile(&mut steps, 0.5).unwrap_or(1.0).clamp(0.1, 2.0)
}

fn percentile(values: &mut [f32], fraction: f32) -> Option<f32> {
    if values.is_empty() {
        return None;
    }
    values.sort_by(f32::total_cmp);
    Some(values[((values.len() - 1) as f32 * fraction).round() as usize])
}

/// Display grid with only the gates of one patch filled in.
pub fn patch_grid(cut: &ElevationCut, patch: &DebrisPatch) -> Option<MomentGrid> {
    let base = cut.moments.get(&MomentType::Reflectivity)?;
    let gates = base.gate_range.gate_count;
    let sampler = Sampler::from_grid(cut, base);
    let mut values = vec![f32::NAN; base.radial_count() * gates];
    for &(radial, gate) in &patch.gates {
        if let Some(row) = sampler.row_by_radial[radial] {
            values[row * gates + gate] = patch.score;
        }
    }
    Some(MomentGrid {
        moment: MomentType::Unknown("PTDS".to_owned()),
        gate_range: base.gate_range.clone(),
        scale: 1.0,
        offset: 0.0,
        nodata: None,
        range_folded: None,
        radial_indices: base.radial_indices.clone(),
        storage: MomentStorage::F32(values),
    })
}

#[cfg(test)]
mod tests {
    use super::*;

    fn patch(azimuth_deg: f32, range_km: f32, score: f32) -> DebrisPatch {
        DebrisPatch {
            score,
            azimuth_deg,
            range_km,
            beam_height_km: 0.5,
            area_km2: 3.0,
            cc: 0.7,
            reflectivity_dbz: 55.0,
            zdr_db: Some(0.0),
            couplet: Some(Couplet {
                delta_v_mps: 50.0,
                shear: 25.0,
                reversed: false,
            }),
            spectrum_width_mps: Some(8.0),
            surrounding_cc: Some(0.98),
            absent_aloft: false,
            confirmed: false,
            stationary: false,
            gates: Vec::new(),
        }
    }

    fn sweep(minute: i64, patches: Vec<DebrisPatch>, plumes: Vec<Plume>) -> SweepDebris {
        let start: DateTime<Utc> = "2024-05-21T20:00:00Z".parse().unwrap();
        SweepDebris {
            cut_index: 0,
            time: start + Duration::minutes(minute),
            patches,
            plumes,
        }
    }

    /// Values at a point `(km clockwise, km beyond)` of the scene's centre.
    struct Scene {
        reflectivity: fn(f32, f32) -> f32,
        cc: fn(f32, f32) -> f32,
        velocity: fn(f32, f32) -> f32,
        elevation_deg: f32,
    }

    const SCENE_AZIMUTH: f32 = 45.0;
    const SCENE_RANGE_KM: f32 = 40.0;

    fn near(across: f32, beyond: f32, radius_km: f32) -> bool {
        across.hypot(beyond) <= radius_km
    }

    /// 25 m/s either side of the centre, dying out with distance. Clockwise is away.
    fn couplet(across: f32, beyond: f32) -> f32 {
        let r = across.hypot(beyond).max(0.01);
        let speed = if r < 1.0 { 25.0 * r } else { 25.0 / r };
        speed * across / r
    }

    const TORNADO: Scene = Scene {
        reflectivity: |a, b| if near(a, b, 1.2) { 58.0 } else { 45.0 },
        cc: |a, b| if near(a, b, 1.2) { 0.65 } else { 0.98 },
        velocity: couplet,
        elevation_deg: 0.5,
    };

    impl Scene {
        fn cut(&self, moments: &[MomentType]) -> ElevationCut {
            let gate_range = GateRange {
                first_gate_m: 2_000,
                gate_spacing_m: 250,
                gate_count: 300,
            };
            let mut cut = ElevationCut::new(self.elevation_deg, None);
            cut.radials = (0..720)
                .map(|i| radar_core::Radial {
                    azimuth_deg: i as f32 * 0.5,
                    // The antenna settles during the first radials.
                    elevation_deg: self.elevation_deg - if i < 20 { 0.2 } else { 0.0 },
                    time_offset_ms: 72_000_000,
                    gate_range: gate_range.clone(),
                    nyquist_velocity_mps: Some(32.0),
                    radial_status: None,
                })
                .collect();
            cut.elevation_deg = cut.radials[0].elevation_deg;
            for moment in moments {
                let values = cut
                    .radials
                    .iter()
                    .flat_map(|radial| {
                        let turn = (radial.azimuth_deg - SCENE_AZIMUTH).to_radians();
                        (0..gate_range.gate_count).map(move |gate| {
                            let range_km = 2.0 + gate as f32 * 0.25;
                            (
                                range_km * turn.sin(),
                                range_km * turn.cos() - SCENE_RANGE_KM,
                            )
                        })
                    })
                    .map(|(a, b)| match moment {
                        MomentType::Reflectivity => (self.reflectivity)(a, b),
                        MomentType::CorrelationCoefficient => (self.cc)(a, b),
                        MomentType::Velocity => (self.velocity)(a, b),
                        MomentType::SpectrumWidth => 6.0,
                        _ => 0.3,
                    })
                    .collect();
                let grid = MomentGrid {
                    moment: moment.clone(),
                    gate_range: gate_range.clone(),
                    scale: 1.0,
                    offset: 0.0,
                    nodata: None,
                    range_folded: None,
                    radial_indices: (0..cut.radials.len()).collect(),
                    storage: MomentStorage::F32(values),
                };
                cut.moments.insert(moment.clone(), grid);
            }
            cut
        }

        fn dual_pol(&self) -> ElevationCut {
            self.cut(&[
                MomentType::Reflectivity,
                MomentType::CorrelationCoefficient,
                MomentType::DifferentialReflectivity,
            ])
        }

        fn doppler(&self) -> ElevationCut {
            self.cut(&[MomentType::Velocity, MomentType::SpectrumWidth])
        }
    }

    fn volume(cuts: Vec<ElevationCut>) -> RadarVolume {
        let start = "2024-05-21T20:00:00Z".parse().unwrap();
        let mut volume = RadarVolume::new(radar_core::RadarSite::new("KTST"), start);
        volume.cuts = cuts;
        volume
    }

    fn sweeps(cuts: Vec<ElevationCut>) -> Vec<SweepDebris> {
        match analyze_volume(&volume(cuts)) {
            VolumeDebris::Scored(sweeps) => sweeps,
            _ => panic!("expected a scored volume"),
        }
    }

    fn score(scene: Scene) -> f32 {
        sweeps(vec![scene.dual_pol(), scene.doppler()])[0].score()
    }

    #[test]
    fn debris_in_a_couplet_scores_high_at_the_right_place() {
        let found = sweeps(vec![TORNADO.dual_pol(), TORNADO.doppler()]);
        let patch = &found[0].patches[0];
        assert!(patch.score >= 90.0, "{patch:?}");
        assert!((patch.azimuth_deg - SCENE_AZIMUTH).abs() < 0.5, "{patch:?}");
        assert!((patch.range_km - SCENE_RANGE_KM).abs() < 0.3, "{patch:?}");
        assert!(!patch.couplet.unwrap().reversed);
    }

    #[test]
    fn low_cc_without_rotation_scores_zero() {
        assert_eq!(
            score(Scene {
                velocity: |_, _| 10.0,
                ..TORNADO
            }),
            0.0
        );
    }

    #[test]
    fn rotation_without_low_cc_scores_zero() {
        assert_eq!(
            score(Scene {
                cc: |_, _| 0.98,
                ..TORNADO
            }),
            0.0
        );
    }

    #[test]
    fn rotation_elsewhere_does_not_count() {
        assert_eq!(
            score(Scene {
                velocity: |a, b| couplet(a - 8.0, b),
                ..TORNADO
            }),
            0.0
        );
    }

    #[test]
    fn low_cc_everywhere_is_marked_down() {
        let clutter = score(Scene {
            cc: |a, b| if near(a, b, 1.2) { 0.65 } else { 0.86 },
            ..TORNADO
        });
        assert!(clutter < REPORT_SCORE, "{clutter}");
    }

    #[test]
    fn every_repeat_of_the_low_sweep_is_searched() {
        // The repeats' first radials read lower and higher than the sweep itself.
        let mut cuts = Vec::new();
        for first_radial in [0.27, 0.70] {
            let (mut dual_pol, mut doppler) = (TORNADO.dual_pol(), TORNADO.doppler());
            dual_pol.elevation_deg = first_radial;
            doppler.elevation_deg = first_radial;
            cuts.extend([dual_pol, doppler]);
        }
        let upper = Scene {
            elevation_deg: 1.5,
            ..TORNADO
        };
        cuts.extend([upper.dual_pol(), upper.doppler()]);
        let found: Vec<usize> = sweeps(cuts).iter().map(|s| s.cut_index).collect();
        assert_eq!(found, [0, 2]);
    }

    #[test]
    fn volumes_that_cannot_be_checked_say_why() {
        let velocity_only = volume(vec![TORNADO.doppler()]);
        assert!(matches!(
            analyze_volume(&velocity_only),
            VolumeDebris::NoDualPol
        ));
        let dual_pol_only = volume(vec![TORNADO.dual_pol()]);
        assert!(matches!(
            analyze_volume(&dual_pol_only),
            VolumeDebris::NoVelocity
        ));
    }

    #[test]
    fn a_single_sweep_cannot_score_high() {
        let mut alone = [
            sweep(0, vec![patch(45.0, 40.0, 95.0)], vec![]),
            sweep(5, vec![], vec![]),
        ];
        link_sweeps(&mut alone);
        assert_eq!(alone[0].score(), UNCONFIRMED_CAP);

        // 6 km in 5 minutes is 20 m/s, an ordinary storm speed.
        let mut moving = [
            sweep(0, vec![patch(45.0, 40.0, 95.0)], vec![]),
            sweep(5, vec![patch(45.0, 46.0, 90.0)], vec![]),
        ];
        link_sweeps(&mut moving);
        assert_eq!([moving[0].score(), moving[1].score()], [95.0, 90.0]);
        assert!(moving[0].patches[0].confirmed);

        let mut elsewhere = [
            sweep(0, vec![patch(45.0, 40.0, 95.0)], vec![]),
            sweep(5, vec![patch(45.0, 90.0, 90.0)], vec![]),
        ];
        link_sweeps(&mut elsewhere);
        assert_eq!(elsewhere[0].score(), UNCONFIRMED_CAP);
    }

    #[test]
    fn an_echo_that_never_moves_is_marked_down() {
        let mut fixed: Vec<SweepDebris> = (0..5)
            .map(|i| sweep(i * 5, vec![patch(45.0, 40.0, 90.0)], vec![]))
            .collect();
        link_sweeps(&mut fixed);
        assert!(fixed
            .iter()
            .all(|s| s.patches[0].stationary && s.score() < REPORT_SCORE));
    }

    #[test]
    fn fallout_needs_an_earlier_signature_and_a_new_plume() {
        let source = || {
            let mut debris = patch(0.0, 40.0, 90.0);
            debris.confirmed = true;
            vec![debris]
        };
        let plume = |range_km| {
            vec![Plume {
                azimuth_deg: 0.0,
                range_km,
                area_km2: 120.0,
            }]
        };

        let seen = [
            sweep(0, source(), vec![]),
            sweep(5, vec![], plume(60.0)),
            sweep(10, vec![], plume(65.0)),
        ];
        let fallout = find_fallout(&seen).expect("fallout");
        assert_eq!(fallout.plume.range_km, 65.0);
        assert_eq!(fallout.last_seen - fallout.first_seen, Duration::minutes(5));

        let no_signature = [
            sweep(0, vec![], vec![]),
            sweep(5, vec![], plume(60.0)),
            sweep(10, vec![], plume(65.0)),
        ];
        assert!(find_fallout(&no_signature).is_none());
        let already_there = [
            sweep(0, vec![], plume(58.0)),
            sweep(5, source(), plume(60.0)),
            sweep(10, vec![], plume(62.0)),
            sweep(15, vec![], plume(65.0)),
        ];
        assert!(find_fallout(&already_there).is_none());
        let at_the_tornado = [
            sweep(0, source(), vec![]),
            sweep(5, vec![], plume(42.0)),
            sweep(10, vec![], plume(43.0)),
        ];
        assert!(find_fallout(&at_the_tornado).is_none());
    }

    #[test]
    fn broad_weak_low_cc_echo_is_a_plume_not_debris() {
        let scene = Scene {
            reflectivity: |a, b| if near(a, b, 5.0) { 22.0 } else { 5.0 },
            cc: |a, b| if near(a, b, 5.0) { 0.78 } else { 0.98 },
            ..TORNADO
        };
        let found = sweeps(vec![scene.dual_pol(), scene.doppler()]);
        assert!(found[0].patches.is_empty());
        assert_eq!(found[0].plumes.len(), 1);
        assert!((found[0].plumes[0].area_km2 - 78.0).abs() < 12.0);
    }
}
