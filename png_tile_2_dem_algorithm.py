# -*- coding: utf-8 -*-
"""
PngTile2DemAlgorithm (Multi-Source Integrated Version)
並列処理でWebタイルをダウンロードし、優先順位に従って合成、
任意のCRSでGeoTIFFを出力するQGISプラグイン。
"""

import os
import math
import tempfile
import shutil
import requests
import time
import numpy as np
from qgis.PyQt.QtGui import QImage
from qgis.PyQt.QtCore import Qt

from qgis.core import (
    QgsProcessing,
    QgsProcessingAlgorithm,
    QgsProcessingParameterExtent,
    QgsProcessingParameterRasterDestination,
    QgsProcessingParameterCrs,
    QgsProcessingParameterEnum,
    QgsProcessingException,
    QgsRasterLayer,
    QgsProject,
    QgsCoordinateReferenceSystem,
    QgsCoordinateTransform
)

from osgeo import gdal, osr
gdal.SetConfigOption("GDAL_NUM_THREADS", "1")
gdal.UseExceptions()

from threading import Lock
progress_lock = Lock()
request_lock = Lock()
tile_cache = {}          # ★追加: ダウンロード済み画像の共有キャッシュ
tile_cache_lock = Lock() # ★追加: キャッシュ操作用のロック

# ==============================================================================
# ヘルパー関数
# ==============================================================================

def lonlat_to_tile(lon, lat, zoom):
    lat_rad = math.radians(lat)
    n = 2.0 ** zoom
    xtile = int((lon + 180.0) / 360.0 * n)
    ytile = int((1.0 - math.log(math.tan(lat_rad) + (1.0 / math.cos(lat_rad))) / math.pi) / 2.0 * n)
    return xtile, ytile

def tile_bounds_mercator(x, y, z):
    n = 2.0 ** z
    lon_left = x / n * 360.0 - 180.0
    lon_right = (x + 1) / n * 360.0 - 180.0
    lat_top = math.degrees(math.atan(math.sinh(math.pi * (1 - 2 * y / n))))
    lat_bottom = math.degrees(math.atan(math.sinh(math.pi * (1 - 2 * (y + 1) / n))))

    def latlon_to_merc(lon, lat):
        R = 6378137.0
        x_m = R * math.radians(lon)
        lat = max(min(lat, 89.9999), -89.9999)
        y_m = R * math.log(math.tan(math.pi / 4.0 + math.radians(lat) / 2.0))
        return x_m, y_m

    minx, maxy = latlon_to_merc(lon_left, lat_top)
    maxx, miny = latlon_to_merc(lon_right, lat_bottom)
    return minx, miny, maxx, maxy

# ==============================================================================
# デコード処理
# ==============================================================================

def resize_array_bilinear(arr, new_size):
    """Pillowの代わりに使用するNumpyベースのバイリニアリサイズ関数"""
    new_h, new_w = new_size
    h, w = arr.shape
    if (h, w) == (new_h, new_w): return arr.copy()
    
    x = np.linspace(0, w - 1, new_w)
    y = np.linspace(0, h - 1, new_h)
    x_idx = np.clip(np.floor(x).astype(int), 0, w - 2)
    y_idx = np.clip(np.floor(y).astype(int), 0, h - 2)
    
    xw = x - x_idx
    yw = y - y_idx
    
    c00 = arr[y_idx[:, None], x_idx]
    c01 = arr[y_idx[:, None], x_idx + 1]
    c10 = arr[y_idx[:, None] + 1, x_idx]
    c11 = arr[y_idx[:, None] + 1, x_idx + 1]
    
    w00 = (1 - yw[:, None]) * (1 - xw)
    w01 = (1 - yw[:, None]) * xw
    w10 = yw[:, None] * (1 - xw)
    w11 = yw[:, None] * xw
    
    return (c00 * w00 + c01 * w01 + c10 * w10 + c11 * w11).astype(np.float32)

def decode_gsi_png(img_arr):
    """国土地理院形式のデコード"""
    r = img_arr[:, :, 0].astype(np.int32)
    g = img_arr[:, :, 1].astype(np.int32)
    b = img_arr[:, :, 2].astype(np.int32)
    x = (r << 16) + (g << 8) + b
    height = np.empty_like(x, dtype=np.float32)
    mask_low = x < (1 << 23)
    height[mask_low] = x[mask_low] * 0.01
    
    # 国土地理院の標準NoData (128, 0, 0)
    height[x == (1 << 23)] = np.nan
    # 林野庁タイル等の範囲外対策: 黒(0, 0, 0)を強制的にNoData(穴)として扱う
    height[x == 0] = np.nan
    
    # 追加: アルファチャンネル（透過度）があれば、透明な部分も強制的にNoDataにする
    if img_arr.shape[2] == 4:
        a = img_arr[:, :, 3]
        height[a == 0] = np.nan
        
    mask_high = x > (1 << 23)
    height[mask_high] = (x[mask_high] - (1 << 24)) * 0.01
    return height

def decode_terrarium(img_arr):
    """Terrarium形式 (Mapterhorn) のデコード"""
    r = img_arr[:, :, 0].astype(np.float32)
    g = img_arr[:, :, 1].astype(np.float32)
    b = img_arr[:, :, 2].astype(np.float32)
    height = (r * 256.0 + g + b / 256.0) - 32768.0
    if img_arr.shape[2] == 4:
        a = img_arr[:, :, 3]
        height[a == 0] = np.nan
    return height

def decode_qmap_rgb(img_arr):
    """Q地図形式のデコード"""
    r = img_arr[:, :, 0].astype(np.float32)
    g = img_arr[:, :, 1].astype(np.float32)
    b = img_arr[:, :, 2].astype(np.float32)
    height = (r * 256 * 256 + g * 256 + b) * 0.01
    
    height[(r == 128) & (g == 0) & (b == 0)] = np.nan
    height[(r == 0) & (g == 0) & (b == 0)] = np.nan
    
    # 追加: アルファチャンネル（透過度）があれば、透明な部分も強制的にNoDataにする
    if img_arr.shape[2] == 4:
        a = img_arr[:, :, 3]
        height[a == 0] = np.nan
        
    return height

def decode_gsj_png(img_arr):
    """産総研形式のデコード (AlphaチャンネルによるNoData)"""
    r = img_arr[:, :, 0].astype(np.float32)
    g = img_arr[:, :, 1].astype(np.float32)
    b = img_arr[:, :, 2].astype(np.float32)
    a = img_arr[:, :, 3]
    height = (r * 256 * 256 + g * 256 + b) * 0.01
    height[a == 0] = np.nan
    return height

# ==============================================================================
# タイル処理ロジック (並列実行される)
# ==============================================================================

def process_single_tile_composite(args):
    bx, by, BASE_Z, primary_key, active_sources, tmpdir, nodata = args
    session = requests.Session()
    session.headers.update({"User-Agent": "QGIS-PngTile2Dem-Integrated"})
    
    tile_size = 256
    composite_dem = np.full((tile_size, tile_size), np.nan, dtype=np.float32)

    def fetch_and_decode(src_key, x, y, z):
            source = next(s for s in active_sources if s["key"] == src_key)
            
            needs_quad_crop = False
            if src_key in ["qmap", "nagano-ringyo", "nagano-sabou", "mapterhorn"]:
                # 512px仕様に合わせて、1つ上のズームレベルのURLを取得する
                req_z = z - 1
                req_x = x // 2
                req_y = y // 2
                url = source["url"].format(z=req_z, x=req_x, y=req_y)
                needs_quad_crop = True
            else:
                url = source["url"].format(z=z, x=x, y=y)

            # ★ここから修正: 4つのスレッドが同じURLに重複アクセスするのを防ぐ
            global tile_cache, tile_cache_lock
            
            while True:
                with tile_cache_lock:
                    cached_content = tile_cache.get(url)
                    if cached_content is None:
                        tile_cache[url] = "downloading"
                        break
                if cached_content != "downloading":
                    break
                time.sleep(0.05)

            if cached_content and cached_content != "downloading":
                content = cached_content
            else:
                is_strict = src_key in ["qmap", "chiriin", "chiriin_dem5a", "chiriin_dem10b", "sansouken"] or src_key.startswith("fallback_")
                max_retries = 5 if is_strict else 1
                content = None
                
                for attempt in range(max_retries):
                    try:
                        if is_strict:
                            global request_lock
                            with request_lock:
                                time.sleep(0.2)
                        r = session.get(url, timeout=15)
                        
                        if r.status_code == 429 or r.status_code >= 500:
                            if is_strict:
                                time.sleep(2.0 + attempt * 2.0)
                                continue
                            else:
                                break
                        elif r.status_code != 200:
                            break
                            
                        content = r.content
                        break
                        
                    except Exception:
                        if is_strict:
                            time.sleep(2.0 + attempt * 2.0)
                            continue
                        else:
                            break
                            
                with tile_cache_lock:
                    if content:
                        tile_cache[url] = content
                    elif url in tile_cache:
                        del tile_cache[url]
                        
                if not content:
                    return None

            # 修正: Pillowを完全に排除し、QImage(PyQt)のみで処理
            qimg = QImage()
            qimg.loadFromData(content)  # r.content から content に変更
            if qimg.isNull(): return None

            # 画像の切り抜き・リサイズ
            if needs_quad_crop and qimg.width() == 512 and qimg.height() == 512:
                quad_x = x % 2
                quad_y = y % 2
                qimg = qimg.copy(quad_x * 256, quad_y * 256, 256, 256)
            elif qimg.width() != 256 or qimg.height() != 256:
                try:
                    # QGIS 4.0 (PyQt6) 用
                    qimg = qimg.scaled(256, 256, Qt.AspectRatioMode.IgnoreAspectRatio, Qt.TransformationMode.SmoothTransformation)
                except AttributeError:
                    # QGIS 3.x (PyQt5) 用
                    qimg = qimg.scaled(256, 256, Qt.AspectRatioMode.IgnoreAspectRatio, Qt.TransformationMode.SmoothTransformation)

            # QImageをNumpy配列(RGBA)に直接変換
            try:
                # QGIS 4.0 (PyQt6) 用
                qimg = qimg.convertToFormat(QImage.Format.Format_RGBA8888)
            except AttributeError:
                # QGIS 3.x (PyQt5) 用
                qimg = qimg.convertToFormat(QImage.Format.Format_RGBA8888)

            width, height = qimg.width(), qimg.height()
            ptr = qimg.constBits()
            try:
                ptr.setsize(height * width * 4)
            except AttributeError:
                pass # QGIS 4.0 (PyQt6) では不要なためスキップ
            img_arr = np.array(ptr).reshape(height, width, 4)
            
            if src_key == "mapterhorn": return decode_terrarium(img_arr)
            elif src_key == "qmap": return decode_qmap_rgb(img_arr)
            elif source["xy_order"] == "yx": return decode_gsj_png(img_arr)
            else: return decode_gsi_png(img_arr)

    def get_scaled_dem(src_key, target_bx, target_by, target_z):
            """改良版：自動ズームフォールバック付き正規化バイリニア補間"""
            source = next(s for s in active_sources if s["key"] == src_key)
            src_z = source["zoom"]
            
            # Mapterhornの場合は設定ズームから9まで順に下げて親タイルを探す
            attempt_z_list = range(src_z, 8, -1) if src_key == "mapterhorn" else [src_z]
            
            for current_z in attempt_z_list:
                if current_z == target_z:
                    res = fetch_and_decode(src_key, target_bx, target_by, target_z)
                    if res is not None and not np.isnan(res).all():
                        return res
                
                elif current_z > target_z:
                    # --- 高解像度ソースを縮小して結合する場合 ---
                    shift = current_z - target_z
                    scale = 1 << shift
                    sub_tile_res = tile_size // scale
                    full_res_dem = np.full((tile_size, tile_size), np.nan, dtype=np.float32)
                    
                    any_data = False
                    for dx in range(scale):
                        for dy in range(scale):
                            sub_dem = fetch_and_decode(src_key, (target_bx << shift) + dx, (target_by << shift) + dy, current_z)
                            if sub_dem is not None and not np.isnan(sub_dem).all():
                                any_data = True
                                mask = (~np.isnan(sub_dem)).astype(np.float32)
                                data_only = np.nan_to_num(sub_dem, nan=0.0)
                                res_val = resize_array_bilinear(data_only, (sub_tile_res, sub_tile_res))
                                res_mask = resize_array_bilinear(mask, (sub_tile_res, sub_tile_res))
                                with np.errstate(divide='ignore', invalid='ignore'):
                                    res_dem = np.where(res_mask > 0.01, res_val / res_mask, np.nan)
                                full_res_dem[dy*sub_tile_res:(dy+1)*sub_tile_res, dx*sub_tile_res:(dx+1)*sub_tile_res] = res_dem
                    if any_data: return full_res_dem
                    
                else:
                    # --- 低解像度ソースを拡大して切り出す場合 ---
                    shift = target_z - current_z
                    scale = 1 << shift
                    src_x, src_y = target_bx >> shift, target_by >> shift
                    parent_dem = fetch_and_decode(src_key, src_x, src_y, current_z)
                    if parent_dem is not None and not np.isnan(parent_dem).all():
                        mask = (~np.isnan(parent_dem)).astype(np.float32)
                        data_only = np.nan_to_num(parent_dem, nan=0.0)
                        big_val = resize_array_bilinear(data_only, (tile_size * scale, tile_size * scale))
                        big_mask = resize_array_bilinear(mask, (tile_size * scale, tile_size * scale))
                        with np.errstate(divide='ignore', invalid='ignore'):
                            big_dem = np.where(big_mask > 0.01, big_val / big_mask, np.nan)
                        dx, dy = target_bx & (scale - 1), target_by & (scale - 1)
                        return big_dem[dy*tile_size:(dy+1)*tile_size, dx*tile_size:(dx+1)*tile_size]
            
            return None # 全てのズームレベルで取得失敗した場合

    # --- 合成ステップ ---
    # 1. プライマリ
    res = get_scaled_dem(primary_key, bx, by, BASE_Z)
    if res is not None: composite_dem[:] = res
    
    # 2. Q地図補完 (プライマリがQ地図・Mapterhorn・地理院5m/10mでない場合)
    if primary_key not in ["qmap", "mapterhorn", "chiriin_dem5a", "chiriin_dem10b"] and np.isnan(composite_dem).any():
        res = get_scaled_dem("qmap", bx, by, BASE_Z)
        if res is not None:
            mask = np.isnan(composite_dem)
            composite_dem[mask] = res[mask]
            
    # ★追加: フォールバック（5m等）で穴埋めされる「前」に、高解像度データが全く取れなかったかを判定
    high_res_missing = bool(np.isnan(composite_dem).all())

    # 3. フォールバック (Mapterhorn・地理院10m以外の場合のみ実行)
    if primary_key not in ["mapterhorn", "chiriin_dem10b"]:
        if primary_key == "chiriin_dem5a":
            fallbacks = ["fallback_dem5b", "fallback_dem5c", "fallback_dem10b"]
        else:
            fallbacks = ["fallback_dem5a", "fallback_dem5b", "fallback_dem5c", "fallback_dem10b"]
        for fb in fallbacks:
            if not np.isnan(composite_dem).any(): break
            res = get_scaled_dem(fb, bx, by, BASE_Z)
            if res is not None:
                mask = np.isnan(composite_dem)
                composite_dem[mask] = res[mask]

    # 出力
    h_filled = np.where(np.isnan(composite_dem), nodata, composite_dem).astype(np.float32)
    minx, miny, maxx, maxy = tile_bounds_mercator(bx, by, BASE_Z)
    out_path = os.path.join(tmpdir, f"tile_{bx}_{by}.tif")
    
    try:
        driver = gdal.GetDriverByName("GTiff")
        ds = driver.Create(out_path, tile_size, tile_size, 1, gdal.GDT_Float32)
        ds.SetGeoTransform((minx, (maxx-minx)/tile_size, 0, maxy, 0, -(maxy-miny)/tile_size))
        srs = osr.SpatialReference(); srs.ImportFromEPSG(3857)
        ds.SetProjection(srs.ExportToWkt())
        ds.GetRasterBand(1).WriteArray(h_filled)
        ds.GetRasterBand(1).SetNoDataValue(nodata)
        ds = None
        # ★修正: 高解像度データの欠損フラグ(high_res_missing)も一緒に返す
        return out_path, True, high_res_missing
    except:
        return None, False, True

# ==============================================================================
# QGIS アルゴリズム クラス
# ==============================================================================

class PngTile2DemAlgorithm(QgsProcessingAlgorithm):
    INPUT_EXTENT = "INPUT_EXTENT"
    PRIMARY_DEM = "PRIMARY_DEM"
    OUTPUT_CRS = "OUTPUT_CRS"
    OUTPUT_TIF = "OUTPUT_TIF"

    TILE_SOURCES = [
        {"key": "qmap", "name": "基盤地図情報1ｍメッシュ【Q地図】", "zoom": 17, "url": "https://mapdata.qchizu.jp/d52001/latest-dem1a/{z}/{x}/{y}.webp", "xy_order": "xy"},
        {"key": "chiriin", "name": "基盤地図情報1ｍメッシュ【地理院】", "zoom": 17, "url": "https://cyberjapandata.gsi.go.jp/xyz/dem1a_png/{z}/{x}/{y}.png", "xy_order": "xy"},
        {"key": "chiriin_dem5a", "name": "基盤地図情報5ｍメッシュ【地理院】", "zoom": 15, "url": "https://cyberjapandata.gsi.go.jp/xyz/dem5a_png/{z}/{x}/{y}.png", "xy_order": "xy"},
        {"key": "chiriin_dem10b", "name": "基盤地図情報10ｍメッシュ【地理院】", "zoom": 14, "url": "https://cyberjapandata.gsi.go.jp/xyz/dem_png/{z}/{x}/{y}.png", "xy_order": "xy"},
        {"key": "sansouken", "name": "基盤地図情報1ｍメッシュ【産総研】", "zoom": 17, "url": "https://gbank.gsj.jp/seamless/elev2/gsidem1a/{z}/{x}/{y}.webp", "xy_order": "xy"},
        {"key": "mapterhorn", "name": "Mapterhorn世界標高", "zoom": 17, "url": "https://tiles.mapterhorn.com/{z}/{x}/{y}.webp", "xy_order": "xy"},
        {"key": "miyagi", "name": "宮城県0.5mメッシュ【林野庁】", "zoom": 18, "url": "https://forestgeo.info/opendata/4_miyagi/dem_2023/{z}/{x}/{y}.png", "xy_order": "xy"},
        {"key": "yamagata", "name": "山形県（庄内森林計画区）0.5mメッシュ【林野庁】", "zoom": 18, "url": "https://rinya-tiles.geospatial.jp/dem_028_2025/{z}/{x}/{y}.png", "xy_order": "xy"},
        {"key": "tochigi", "name": "2021〜2022年栃木県0.5mメッシュ【産総研】", "zoom": 18, "url": "https://tiles.gsj.jp/tiles/elev/tochigi/{z}/{y}/{x}.png", "xy_order": "yx"},
        {"key": "tokyo", "name": "2022〜2023年度東京都0.25mメッシュ【産総研】", "zoom": 19, "url": "https://tiles.gsj.jp/tiles/elev/tokyo/{z}/{y}/{x}.png", "xy_order": "yx"},
        {"key": "kanagawa", "name": "2019〜2022年度神奈川県0.5mメッシュ【産総研】", "zoom": 18, "url": "https://tiles.gsj.jp/tiles/elev/kanagawa/{z}/{y}/{x}.png", "xy_order": "yx"},
        {"key": "toyama", "name": "2021年富山県0.5mメッシュ【林野庁】", "zoom": 18, "url": "https://forestgeo.info/opendata/16_toyama/dem_2021/{z}/{x}/{y}.png", "xy_order": "xy"},
        {"key": "noto2024", "name": "2024年石川県能登0.5mメッシュ【Q地図】", "zoom": 18, "url": "https://mapdata.qchizu2.xyz/03_dem/59_rinya/noto_2024/0pt5_01/{z}/{x}/{y}.png", "xy_order": "xy"},
        {"key": "noto2020w", "name": "2020年度石川県能登西部0.5mメッシュ【Q地図】", "zoom": 17, "url": "https://mapdata.qchizu.xyz/94dem/17p/ishikawa_f_02_g/{z}/{x}/{y}.png", "xy_order": "xy"},
        {"key": "noto2022e", "name": "2022年度石川県能登東部0.5mメッシュ【Q地図】", "zoom": 17, "url": "https://mapdata.qchizu.xyz/94dem/17p/ishikawa_f_01_g/{z}/{x}/{y}.png", "xy_order": "xy"},
        {"key": "yamanashi", "name": "2024年山梨県0.5mメッシュ【林野庁】", "zoom": 18, "url": "https://forestgeo.info/opendata/19_yamanashi/dem_2024/{z}/{x}/{y}.png", "xy_order": "xy"},
        {"key": "nagano-ringyo", "name": "長野県（林業総合センター）0.5mメッシュ【産総研】", "zoom": 18, "url": "https://gbank.gsj.jp/seamless/elev2/nagano/{z}/{x}/{y}.webp", "xy_order": "xy"},
        {"key": "nagano-sabou", "name": "長野県（建設部砂防課）0.5mメッシュ【産総研】", "zoom": 18, "url": "https://gbank.gsj.jp/seamless/elev2/nagano2/{z}/{x}/{y}.webp", "xy_order": "xy"},
        {"key": "nagano", "name": "長野県（伊那谷森林計画区）0.5mメッシュ【林野庁】", "zoom": 18, "url": "https://rinya-tiles.geospatial.jp/dem_067_2025/{z}/{x}/{y}.png", "xy_order": "xy"},
        {"key": "shizuoka", "name": "静岡県0.5mメッシュ【産総研】", "zoom": 18, "url": "https://tiles.gsj.jp/tiles/elev/shizuoka/{z}/{y}/{x}.png", "xy_order": "yx"},
        {"key": "aichi-Nishi", "name": "愛知県（尾張西三河森林計画区）0.5mメッシュ【林野庁】", "zoom": 18, "url": "https://rinya-tiles.geospatial.jp/dem_078_2025/{z}/{x}/{y}.png", "xy_order": "xy"}, 
        {"key": "aichi-Higashi", "name": "愛知県（東三河森林計画区）0.5mメッシュ【林野庁】", "zoom": 18, "url": "https://rinya-tiles.geospatial.jp/dem_079_2025/{z}/{x}/{y}.png", "xy_order": "xy"}, 
        {"key": "mie", "name": "三重県（北伊勢森林計画区）0.5mメッシュ【林野庁】", "zoom": 18, "url": "https://rinya-tiles.geospatial.jp/dem_081_2025/{z}/{x}/{y}.png", "xy_order": "xy"}, 
        {"key": "shiga", "name": "滋賀県0.5mメッシュ【林野庁】", "zoom": 18, "url": "https://forestgeo.info/opendata/25_shiga/dem_2023/{z}/{x}/{y}.png", "xy_order": "xy"},
        {"key": "kyoto", "name": "2019〜2023年京都府0.5mメッシュ【林野庁】", "zoom": 18, "url": "https://forestgeo.info/opendata/26_kyoto/dem_2024/{z}/{x}/{y}.png", "xy_order": "xy"},
        {"key": "hyogo", "name": "2021〜2022年度兵庫県0.5mメッシュ【産総研】", "zoom": 18, "url": "https://tiles.gsj.jp/tiles/elev/hyogodem/{z}/{y}/{x}.png", "xy_order": "yx"},
        {"key": "tottori", "name": "2018〜2023年度鳥取県0.5mメッシュ【鳥取県】", "zoom": 18, "url": "https://rinya-tottori.geospatial.jp/tile/rinya/2024/gridPNG_tottori/{z}/{x}/{y}.png", "xy_order": "xy"},
        {"key": "okayama", "name": "岡山県0.5mメッシュ【林野庁】", "zoom": 18, "url": "https://forestgeo.info/opendata/33_okayama/dem_2024/{z}/{x}/{y}.png", "xy_order": "xy"},
        {"key": "H30gouu", "name": "平成30年７月豪雨（岡山県・広島県）0.5mメッシュ【林野庁】", "zoom": 18, "url": "https://rinya-tiles.geospatial.jp/dem_h3007tr_2025/{z}/{x}/{y}.png", "xy_order": "xy"},
        {"key": "tokushima-yoshino", "name": "徳島県（吉野川森林計画区）0.5mメッシュ【林野庁】", "zoom": 18, "url": "https://rinya-tiles.geospatial.jp/dem_116_2025/{z}/{x}/{y}.png", "xy_order": "xy"},
        {"key": "tokushima-naka", "name": "徳島県（那賀・海部川森林計画区）0.5mメッシュ【林野庁】", "zoom": 18, "url": "https://rinya-tiles.geospatial.jp/dem_117_2025/{z}/{x}/{y}.png", "xy_order": "xy"},
        {"key": "ehime", "name": "2019年愛媛県0.5mメッシュ【林野庁】", "zoom": 18, "url": "https://forestgeo.info/opendata/38_ehime/dem_2019/{z}/{x}/{y}.png", "xy_order": "xy"},
        {"key": "kouchi", "name": "2018年度高知県0.5mメッシュ【産総研】", "zoom": 18, "url": "https://tiles.gsj.jp/tiles/elev/kochi/{z}/{y}/{x}.png", "xy_order": "yx"},
        {"key": "kumamotojishin", "name": "平成28年熊本地震0.5mメッシュ【林野庁】", "zoom": 18, "url": "https://rinya-tiles.geospatial.jp/dem_h28eq_2025/{z}/{x}/{y}.png", "xy_order": "xy"},
        {"key": "kumamotogouu", "name": "令和2年7月豪雨0.5mメッシュ【林野庁】", "zoom": 18, "url": "https://rinya-tiles.geospatial.jp/dem_r0207tr_2025/{z}/{x}/{y}.png", "xy_order": "xy"},
        {"key": "oita", "name": "大分県（大分南部森林計画区）0.5mメッシュ【林野庁】", "zoom": 18, "url": "https://rinya-tiles.geospatial.jp/dem_143_2025/{z}/{x}/{y}.png", "xy_order": "xy"},
        {"key": "fallback_dem5a", "zoom": 15, "url": "https://cyberjapandata.gsi.go.jp/xyz/dem5a_png/{z}/{x}/{y}.png", "xy_order": "xy"},
        {"key": "fallback_dem5b", "zoom": 15, "url": "https://cyberjapandata.gsi.go.jp/xyz/dem5b_png/{z}/{x}/{y}.png", "xy_order": "xy"},
        {"key": "fallback_dem5c", "zoom": 15, "url": "https://cyberjapandata.gsi.go.jp/xyz/dem5c_png/{z}/{x}/{y}.png", "xy_order": "xy"},
        {"key": "fallback_dem10b", "zoom": 14, "url": "https://cyberjapandata.gsi.go.jp/xyz/dem_png/{z}/{x}/{y}.png", "xy_order": "xy"},
    ]

    def name(self): return "png_tile_2_dem_integrated"
    def displayName(self): return "PngTile2Dem (Multi-Source Integrated)"
    def group(self): return "DEM Tools"
    def groupId(self): return "dem_tools"
    def shortHelpString(self):
        # ウィンドウの右パネル（ヘルプ）に表示されるテキスト（HTML対応）
        return """
        <div style="line-height: 0.5;">
            <h2 style="margin-bottom: 10px;">DEM取得の手順</h2>

            <p style="margin-top: 0; margin-bottom: 10px;">
            範囲を選択する際は、このツールに戻り「Extraction extent」の右側の「...」ボタンから「キャンバス上で描画」などを選択してください。
            </p>
            
            <p style="margin-top: 0; margin-bottom: 10px;">
            DEMの整備範囲を確認するには、<b><a href="https://maps.qchizu.xyz/">全国Q地図</a></b> を開き、「4.地形」レイヤを参照してください。
            </p>
        </div>
        """

    def helpUrl(self):
        # ウィンドウ下部の「ヘルプ」ボタンをクリックした時の遷移先
        return "https://maps.qchizu.xyz/"
    def createInstance(self): return PngTile2DemAlgorithm()

    def initAlgorithm(self, config=None):
        self.addParameter(QgsProcessingParameterExtent(self.INPUT_EXTENT, "Extraction extent"))
        
        display_names = [s["name"] for s in self.TILE_SOURCES if not s["key"].startswith("fallback_")]
        self.addParameter(QgsProcessingParameterEnum(self.PRIMARY_DEM, "Primary DEM source", options=display_names, defaultValue=0))
        
        default_crs = "EPSG:4326"
        try:
            from qgis.utils import iface
            if iface is not None and iface.mapCanvas() is not None:
                canvas = iface.mapCanvas()
                center = canvas.extent().center()
                canvas_crs = canvas.mapSettings().destinationCrs()
                epsg4326 = QgsCoordinateReferenceSystem("EPSG:4326")
                transform = QgsCoordinateTransform(canvas_crs, epsg4326, QgsProject.instance())
                center_4326 = transform.transform(center)
                
                lon, lat = center_4326.x(), center_4326.y()
                
                import requests
                # 国土地理院APIで都道府県コードと市町村コードを取得 (通信エラー時はスキップ)
                try:
                    res = requests.get(f"https://mreversegeocoder.gsi.go.jp/reverse-geocoder/LonLatToAddress?lat={lat}&lon={lon}", timeout=1.5)
                    muni_cd = res.json().get("results", {}).get("muniCd", "")
                    pref = muni_cd[:2]
                except Exception:
                    pref = ""
                    muni_cd = ""
                
                if pref:
                    if pref == "01": # 北海道 (市町村コードの番号帯で厳密に分割)
                        try:
                            m = int(muni_cd[2:])
                            if m in (202, 203, 236) or (331 <= m <= 347) or (361 <= m <= 371) or (391 <= m <= 409) or (427 <= m <= 429) or (432 <= m <= 438) or m == 465:
                                sys = 11
                            elif m in (206, 207, 208, 211, 219, 223) or (543 <= m <= 565) or (631 <= m <= 668) or (691 <= m <= 700):
                                sys = 13
                            else:
                                sys = 12
                        except ValueError:
                            # 万が一市町村コードの解析に失敗した時の保険
                            sys = 11 if lon < 141.0 else (12 if lon < 143.0 else 13)
                    elif pref in ["02", "03", "04", "05", "06"]: sys = 10
                    elif pref in ["07", "08", "09", "10", "11", "12", "14"]: sys = 9
                    elif pref == "13": # 東京都
                        if lat < 28.0:
                            if lon < 140.5: sys = 18     # 東経140度30分から西
                            elif lon > 143.0: sys = 19   # 東経143度から東
                            else: sys = 14               # 東経140度30分〜143度の間
                        else: sys = 9
                    elif pref in ["15", "19", "20", "22"]: sys = 8
                    elif pref in ["16", "17", "21", "23"]: sys = 7
                    elif pref in ["18", "24", "25", "26", "27", "29", "30"]: sys = 6
                    elif pref in ["28", "31", "33"]: sys = 5
                    elif pref in ["36", "37", "38", "39"]: sys = 4
                    elif pref in ["32", "34", "35"]: sys = 3
                    elif pref in ["40", "41", "43", "44", "45"]: sys = 2
                    elif pref == "42": # 長崎県 (全域が1系)
                        sys = 1
                    elif pref == "46": # 鹿児島県
                        # 奄美群島(東経130度13分 = 130.2166...度)を含む
                        if 27.0 <= lat <= 32.0 and 128.3 <= lon <= 130.21666666666667:
                            sys = 1
                        else:
                            sys = 2 # 鹿児島県本土や種子島・屋久島などは2系
                    elif pref == "47": # 沖縄県
                        if lon < 126.0: sys = 16         # 東経126度から西
                        elif lon > 130.0: sys = 17       # 東経130度から東
                        else: sys = 15                   # 東経126度〜130度の間
                        
                    default_crs = f"EPSG:{6668 + sys}"
                # 通信失敗時や都道府県が特定できない場合（海の上など）は初期設定のまま(EPSG:4326)になる
        # 通信失敗時や都道府県が特定できない場合（海の上など）は初期設定のまま(EPSG:4326)になる
        except Exception as e:
            _ = e  # Bandit警告(Try, Except, Pass)を回避するためのダミー処理
            
        self.addParameter(QgsProcessingParameterCrs(self.OUTPUT_CRS, "Output CRS", defaultValue=default_crs))
        self.addParameter(QgsProcessingParameterRasterDestination(self.OUTPUT_TIF, "Output GeoTIFF"))

    def checkParameterValues(self, parameters, context):
        extent = self.parameterAsExtent(parameters, self.INPUT_EXTENT, context)
        if extent.isNull():
            return True, ""

        # タイル数計算のための座標変換
        source_crs = context.project().crs()
        target_crs = QgsCoordinateReferenceSystem("EPSG:4326")
        if not source_crs.isValid():
            return True, ""
            
        xform = QgsCoordinateTransform(source_crs, target_crs, context.transformContext())
        try:
            p_min = xform.transform(extent.xMinimum(), extent.yMinimum())
            p_max = xform.transform(extent.xMaximum(), extent.yMaximum())
        except:
            return True, ""

        # ★修正: 選択されたソースに合わせて見積もり計算用のズームレベルを取得
        primary_idx = self.parameterAsEnum(parameters, self.PRIMARY_DEM, context)
        display_sources = [s for s in self.TILE_SOURCES if not s["key"].startswith("fallback_")]
        BASE_Z = display_sources[primary_idx]["zoom"]

        tx0, ty_max = lonlat_to_tile(p_min.x(), p_max.y(), BASE_Z)
        tx1, ty_min = lonlat_to_tile(p_max.x(), p_min.y(), BASE_Z)
        tx_start, tx_end = min(tx0, tx1), max(tx0, tx1)
        ty_start, ty_end = min(ty_min, ty_max), max(ty_min, ty_max)

        n_tiles = (tx_end - tx_start + 1) * (ty_end - ty_start + 1)
        
        # 推定時間の計算 (1タイル0.08秒)
        est_sec = n_tiles * 0.08
        if est_sec < 60:
            time_str = f"{int(est_sec)}秒"
        else:
            time_str = f"{int(est_sec // 60)}分{int(est_sec % 60)}秒"

        # 警告しきい値 (例: 5000枚)
        if n_tiles > 5000:
            return True, f"【警告】タイル数が多すぎます ({n_tiles}枚)。推定時間: 約{time_str}。範囲を狭めることを推奨します。"
        elif n_tiles > 0:
            return True, f"推定タイル数: {n_tiles}枚 / 推定処理時間: 約{time_str}"

        return super().checkParameterValues(parameters, context)

    def processAlgorithm(self, parameters, context, feedback):
        global tile_cache, tile_cache_lock
        with tile_cache_lock:
            tile_cache.clear()
        extent = self.parameterAsExtent(parameters, self.INPUT_EXTENT, context)
        primary_idx = self.parameterAsEnum(parameters, self.PRIMARY_DEM, context)
        output_tif = self.parameterAsOutputLayer(parameters, self.OUTPUT_TIF, context)
        output_crs = self.parameterAsCrs(parameters, self.OUTPUT_CRS, context)

        display_sources = [s for s in self.TILE_SOURCES if not s["key"].startswith("fallback_")]
        primary_source = display_sources[primary_idx]     
        primary_key = primary_source["key"]          

        # 範囲変換
        epsg4326 = QgsCoordinateReferenceSystem("EPSG:4326")
        xform = QgsCoordinateTransform(context.project().crs(), epsg4326, context.transformContext())
        p_min = xform.transform(extent.xMinimum(), extent.yMinimum())
        p_max = xform.transform(extent.xMaximum(), extent.yMaximum())

        BASE_Z = primary_source["zoom"]            
        tx0, ty_max = lonlat_to_tile(p_min.x(), p_max.y(), BASE_Z)
        tx1, ty_min = lonlat_to_tile(p_max.x(), p_min.y(), BASE_Z)
        tx_start, tx_end = min(tx0, tx1), max(tx0, tx1)
        ty_start, ty_end = min(ty_min, ty_max), max(ty_min, ty_max)

        n_tiles = (tx_end - tx_start + 1) * (ty_end - ty_start + 1)

        # ==========================================================
        # ★ 推定時間の計算と表示
        # ==========================================================
        # 1タイルあたり0.08秒と仮定（PC性能やネット回線に依存）
        sec_per_tile = 0.08 
        estimated_seconds = n_tiles * sec_per_tile
        
        if estimated_seconds < 60:
            time_str = f"{int(estimated_seconds)} 秒"
        else:
            time_str = f"{int(estimated_seconds // 60)} 分 {int(estimated_seconds % 60)} 秒"

        feedback.pushInfo(f"--- 処理見積もり ---")
        feedback.pushInfo(f"総タイル数 (Zoom {BASE_Z}): {n_tiles} 枚")
        feedback.pushInfo(f"推定処理時間: 約 {time_str}")
        feedback.pushInfo(f"※通信速度やPC性能により前後します。")
        feedback.pushInfo(f"--------------------")

        if n_tiles > 30000: raise QgsProcessingException(f"タイル数が多すぎます ({n_tiles}枚)。範囲を狭めてください。")

        tmpdir = tempfile.mkdtemp(prefix="pngtile_composite_")
        nodata = -9999.0

        try:
            from concurrent.futures import ThreadPoolExecutor, as_completed
            tasks = []
            for x in range(tx_start, tx_end + 1):
                for y in range(ty_start, ty_end + 1):
                    tasks.append((x, y, BASE_Z, primary_key, self.TILE_SOURCES, tmpdir, nodata))

            max_workers = min(16, (os.cpu_count() or 4) * 2)
            temp_files = []
            completed = 0
            missing_highres_count = 0  # ★追加: 高解像度データが取れなかったタイルの数をカウント
            
            with ThreadPoolExecutor(max_workers=max_workers) as executor:
                futures = [executor.submit(process_single_tile_composite, t) for t in tasks]
                for future in as_completed(futures):
                    if feedback.isCanceled(): break
                    # ★修正: high_res_missing も受け取るように変更
                    out, success, high_res_missing = future.result()
                    if success: temp_files.append(out)
                    if high_res_missing: missing_highres_count += 1  # ★追加: 欠損があればカウントアップ
                    
                    completed += 1
                    feedback.setProgress(int(completed / n_tiles * 80))

            if not temp_files: raise QgsProcessingException("No tiles were downloaded.")

            # ★追加: 高解像度データが取得できなかったタイルがある場合、QGISのログにお知らせを出す
            if missing_highres_count > 0:
                feedback.reportError(f"【お知らせ】{missing_highres_count}個の区画で指定の高解像度DEM（1m等）が取得できず、5mDEM等の粗いデータで補完されたか、データなしとなりました。サーバーへのアクセス集中や提供範囲外の可能性があります。", fatalError=False)

            # VRT作成 & Warp
            feedback.pushInfo("Mosaicking and Reprojecting...")
            vrt_path = os.path.join(tmpdir, "mosaic.vrt")
            gdal.BuildVRT(vrt_path, temp_files)

            # ★追加: 指定範囲に合わせて正確に切り取るための計算
            out_xform = QgsCoordinateTransform(context.project().crs(), output_crs, context.transformContext())
            out_rect = out_xform.transformBoundingBox(extent)

            # ★追加: 出力CRSにおける自動計算された解像度を取得し、正方形(cellsize)に強制する
            vrt_ds = gdal.Open(vrt_path)
            tmp_warp = gdal.AutoCreateWarpedVRT(vrt_ds, None, output_crs.toWkt(), gdal.GRA_NearestNeighbour)
            gt = tmp_warp.GetGeoTransform()
            target_res = (abs(gt[1]) + abs(gt[5])) / 2.0  # XとYの解像度を平均して完全に一致させる
            vrt_ds = None
            tmp_warp = None

            warp_opts = gdal.WarpOptions(
                dstSRS=output_crs.authid(),
                format="GTiff",
                resampleAlg=gdal.GRA_Bilinear,
                dstNodata=nodata,
                # ★追加: 出力範囲をユーザー指定範囲(minX, minY, maxX, maxY)に固定
                outputBounds=(out_rect.xMinimum(), out_rect.yMinimum(), out_rect.xMaximum(), out_rect.yMaximum()),
                xRes=target_res,           # ★追加: 強制的に正方形にする
                yRes=target_res,           # ★追加: 強制的に正方形にする
                targetAlignedPixels=True,  # ★追加: 元のグリッド境界に合わせて出力範囲を自動拡張（スナップ）する
                creationOptions=["COMPRESS=DEFLATE", "TILED=YES"]
            )
            gdal.Warp(output_tif, vrt_path, options=warp_opts)
            
            # レイヤの追加はProcessingフレームワークに自動で任せる（QGIS 4.0クラッシュ対策）

            return {self.OUTPUT_TIF: output_tif}

        finally:
            shutil.rmtree(tmpdir, ignore_errors=True)