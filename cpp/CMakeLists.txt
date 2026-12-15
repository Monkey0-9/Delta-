cmake_minimum_required(VERSION 3.16)
project(delta_cpp LANGUAGES CXX)

set(CMAKE_CXX_STANDARD 20)
set(CMAKE_CXX_STANDARD_REQUIRED ON)
set(CMAKE_CXX_EXTENSIONS OFF)

add_library(delta_cpp SHARED delta_cpp.cpp)
target_include_directories(delta_cpp PUBLIC ${CMAKE_CURRENT_SOURCE_DIR})

enable_testing()
add_executable(test_delta_cpp test_delta_cpp.cpp)
target_link_libraries(test_delta_cpp PRIVATE delta_cpp)
add_test(NAME delta_cpp_unit_tests COMMAND test_delta_cpp)
