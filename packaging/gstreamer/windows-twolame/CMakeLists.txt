cmake_minimum_required(VERSION 3.25)
project(gst_twolame_windows LANGUAGES C)

if(NOT MSVC OR NOT CMAKE_SIZEOF_VOID_P EQUAL 8)
    message(FATAL_ERROR "TwoLAME must be built with MSVC for Windows x64")
endif()

# These directories contain the verified vendor sources and GStreamer SDK.
set(TWOLAME_ROOT "" CACHE PATH "TwoLAME 0.4.0 source directory")
set(GST_GOOD_ROOT "" CACHE PATH "GStreamer Good 1.28.9 source directory")
set(GST_SDK_ROOT "" CACHE PATH "GStreamer 1.28.9 MSVC SDK directory")

set(twolame_sources ath availbits bitbuffer crc dab encode energy fft get_set mem
    psycho_0 psycho_1 psycho_2 psycho_3 psycho_4 psycho_n1 subband twolame util)
list(TRANSFORM twolame_sources PREPEND "${TWOLAME_ROOT}/libtwolame/")
list(TRANSFORM twolame_sources APPEND ".c")
add_library(twolame SHARED ${twolame_sources})
target_compile_definitions(twolame PRIVATE LIBTWOLAME_BUILD DLL_EXPORT _CRT_SECURE_NO_WARNINGS)
# TwoLAME 0.4.0 declares this function without TL_API in its public header.
target_link_options(twolame PRIVATE "/EXPORT:twolame_encode_buffer_float32_interleaved")
target_include_directories(twolame PUBLIC "${TWOLAME_ROOT}/libtwolame")

add_library(gsttwolame MODULE "${GST_GOOD_ROOT}/ext/twolame/gsttwolamemp2enc.c")
target_compile_definitions(gsttwolame PRIVATE
    GETTEXT_PACKAGE="gst-plugins-good-1.0" PACKAGE="gst-plugins-good" VERSION="1.28.9"
    GST_PACKAGE_NAME="GStreamer Good Plug-ins" GST_PACKAGE_ORIGIN="https://gstreamer.freedesktop.org/")
target_include_directories(gsttwolame PRIVATE
    "${GST_SDK_ROOT}/include" "${GST_SDK_ROOT}/include/gstreamer-1.0"
    "${GST_SDK_ROOT}/include/glib-2.0" "${GST_SDK_ROOT}/lib/glib-2.0/include")
target_link_directories(gsttwolame PRIVATE "${GST_SDK_ROOT}/lib")
target_link_libraries(gsttwolame PRIVATE twolame gstreamer-1.0 gstaudio-1.0 gstbase-1.0 gobject-2.0 glib-2.0)
