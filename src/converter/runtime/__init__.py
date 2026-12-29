"""Independent Linux worker supervision service; never runs inside web lifespan."""

from converter.platform_layout import add_platform_package

add_platform_package(__path__, __file__)
