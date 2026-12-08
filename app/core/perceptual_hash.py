from __future__ import annotations

from PIL import Image


def compute_dhash(img: Image.Image, hash_size: int = 8) -> str:
    """
    计算 64 位图片感知哈希（dHash，纯 Pillow 实现，零额外重依赖）：
    原理：
    1. 转为灰度图并缩放到 (9 x 8)
    2. 逐行比较相邻像素亮度（左 > 右 记 1，否则记 0），得到 64 位二进制指纹
    3. 转为 16 位十六进制字符串

    抗对抗效果：黑产把违规图做 JPEG 压缩、缩放尺寸、轻微调亮/加水印，
    SHA-256 会彻底变掉，但 dHash 的汉明距离通常只有 0 ~ 5！
    """
    gray = img.convert("L").resize((hash_size + 1, hash_size), Image.Resampling.LANCZOS)
    pixels = (
        list(gray.get_flattened_data())
        if hasattr(gray, "get_flattened_data")
        else list(gray.getdata())
    )
    bits = 0
    for row in range(hash_size):
        row_start = row * (hash_size + 1)
        for col in range(hash_size):
            left = pixels[row_start + col]
            right = pixels[row_start + col + 1]
            bits = (bits << 1) | (1 if left > right else 0)
    return f"{bits:0{hash_size * hash_size // 4}x}"


def compute_file_dhash(file_path: str) -> str:
    with Image.open(file_path) as img:
        return compute_dhash(img)


def hamming_distance(hex_a: str, hex_b: str) -> int:
    """计算两个十六进制感知哈希的汉明距离（有多少个二进制位不同，越小越相似）。"""
    xor = int(hex_a, 16) ^ int(hex_b, 16)
    return xor.bit_count()
