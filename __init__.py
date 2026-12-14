"""QGIS plugin entry point."""
from .mask_region_copier import MaskRegionCopierPlugin


def classFactory(iface):
    return MaskRegionCopierPlugin(iface)
