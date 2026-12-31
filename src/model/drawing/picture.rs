//! Pixels only: a reference prepared the way upstream's ImagePreprocessor does, and the facts of
//! a drawn picture read from its own bytes.
use image::{DynamicImage, ImageDecoder, ImageFormat, ImageReader, imageops::FilterType};
use std::io::Cursor;

const MAX_DIMENSION: u32 = 4096;
const MAX_PIXELS: u64 = 16_777_216;
pub(super) const MAX_PREPARED: usize = 16_777_216;

pub(super) type Problem = (&'static str, &'static str);

fn decode(data: &[u8]) -> Result<(ImageFormat, DynamicImage), Problem> {
    const CORRUPT: Problem = ("corrupt_image", "图片损坏或无法解析");
    let reader = ImageReader::new(Cursor::new(data))
        .with_guessed_format()
        .map_err(|_| CORRUPT)?;
    let format = reader
        .format()
        .filter(|format| {
            matches!(
                format,
                ImageFormat::Jpeg | ImageFormat::Png | ImageFormat::WebP | ImageFormat::Gif
            )
        })
        .ok_or(("unsupported_format", "可读 JPEG、PNG、WebP、GIF"))?;
    // The JPEG decoder fills a cut scan with grey. A whole one ends its last scan.
    let last = |marker: [u8; 2]| data.windows(2).rposition(|pair| pair == marker);
    if format == ImageFormat::Jpeg && last([0xff, 0xd9]) <= last([0xff, 0xda]) {
        return Err(CORRUPT);
    }
    let mut decoder = reader.into_decoder().map_err(|_| CORRUPT)?;
    let (width, height) = decoder.dimensions();
    if width == 0 || height == 0 {
        return Err(("invalid_dimensions", "图片尺寸无效"));
    }
    if u64::from(width) * u64::from(height) > MAX_PIXELS * 8 {
        return Err(("decompression_bomb", "图片像素规模不安全"));
    }
    let turned = decoder.orientation().map_err(|_| CORRUPT)?;
    // An animation decodes to its first frame.
    let mut image = DynamicImage::from_decoder(decoder).map_err(|_| CORRUPT)?;
    image.apply_orientation(turned);
    Ok((format, image))
}

fn jpeg(image: &DynamicImage, quality: u8) -> Result<Vec<u8>, Problem> {
    let mut flat = image::RgbImage::new(image.width(), image.height());
    if image.color().has_alpha() {
        for (to, from) in flat.pixels_mut().zip(image.to_rgba8().pixels()) {
            let [r, g, b, a] = from.0.map(u32::from);
            let over = |c: u32| ((c * a + 255 * (255 - a) + 127) / 255) as u8;
            to.0 = [over(r), over(g), over(b)];
        }
    } else {
        flat = image.to_rgb8();
    }
    let mut out = Vec::new();
    image::codecs::jpeg::JpegEncoder::new_with_quality(&mut out, quality)
        .encode_image(&flat)
        .map_err(|_| ("frame_encode_failed", "图片无法转换"))?;
    Ok(out)
}

/// One picture as the JPEG every vendor takes, within `most` bytes.
pub(super) fn prepare(data: &[u8], most: usize) -> Result<Vec<u8>, Problem> {
    let (_, mut image) = decode(data)?;
    let (width, height) = (f64::from(image.width()), f64::from(image.height()));
    if (width / height).max(height / width) > 200.0 {
        return Err(("extreme_aspect_ratio", "图片宽高比异常"));
    }
    let scale = (f64::from(MAX_DIMENSION) / width.max(height))
        .min((MAX_PIXELS as f64 / (width * height)).sqrt());
    if scale < 1.0 {
        let side = |n: f64| ((n * scale) as u32).max(1);
        image = image.resize_exact(side(width), side(height), FilterType::Lanczos3);
    }
    for quality in [88, 75, 60, 45] {
        let out = jpeg(&image, quality)?;
        if out.len() <= most {
            return Ok(out);
        }
    }
    Err(("prepared_too_large", "预处理后的图片仍然过大"))
}

/// The real format and size, read from the bytes and decoded once.
pub(super) fn facts(data: &[u8]) -> Option<(&'static str, u32, u32)> {
    let (format, image) = decode(data).ok()?;
    let format = match format {
        ImageFormat::Jpeg => "jpeg",
        ImageFormat::Png => "png",
        ImageFormat::WebP => "webp",
        _ => "gif",
    };
    Some((format, image.width(), image.height()))
}

#[cfg(test)]
pub(super) fn sample(width: u32, height: u32, format: ImageFormat) -> Vec<u8> {
    let mut out = Cursor::new(Vec::new());
    DynamicImage::ImageRgb8(image::RgbImage::from_pixel(
        width,
        height,
        image::Rgb([200, 30, 30]),
    ))
    .write_to(&mut out, format)
    .unwrap();
    out.into_inner()
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn a_reference_becomes_a_bounded_opaque_jpeg() {
        let clear = DynamicImage::ImageRgba8(image::RgbaImage::new(8, 8));
        let mut png = Cursor::new(Vec::new());
        clear.write_to(&mut png, ImageFormat::Png).unwrap();
        let made = prepare(png.get_ref(), MAX_PREPARED).unwrap();
        assert_eq!(facts(&made), Some(("jpeg", 8, 8)));
        // Nothing drawn shows as white, never black.
        let seen = image::load_from_memory(&made).unwrap().to_rgb8();
        assert!(seen.get_pixel(4, 4).0.iter().all(|c| *c > 250));

        let wide = prepare(&sample(5000, 40, ImageFormat::Png), MAX_PREPARED).unwrap();
        assert_eq!(facts(&wide), Some(("jpeg", 4096, 32)));
        assert_eq!(
            prepare(&sample(1000, 2, ImageFormat::Png), MAX_PREPARED)
                .unwrap_err()
                .0,
            "extreme_aspect_ratio"
        );
        for kind in [ImageFormat::Gif, ImageFormat::WebP] {
            assert_eq!(
                facts(&prepare(&sample(9, 7, kind), MAX_PREPARED).unwrap()),
                Some(("jpeg", 9, 7))
            );
        }
    }

    #[test]
    fn a_cut_picture_or_a_web_page_is_not_a_picture() {
        let whole = sample(64, 48, ImageFormat::Png);
        assert_eq!(facts(&whole), Some(("png", 64, 48)));
        assert_eq!(facts(&whole[..whole.len() / 2]), None);
        let photo = sample(64, 48, ImageFormat::Jpeg);
        assert_eq!(facts(&photo), Some(("jpeg", 64, 48)));
        assert_eq!(facts(&photo[..photo.len() - 20]), None);
        assert_eq!(facts(b"<html>expired</html>"), None);
        assert_eq!(
            prepare(b"text", MAX_PREPARED).unwrap_err().0,
            "unsupported_format"
        );
    }
}
