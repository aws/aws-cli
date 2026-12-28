#!/usr/bin/env bats

setup() {
  EXE_BUNDLE_DIR="$BATS_TMPDIR/aws"
  EXE_DIST_DIR="$EXE_BUNDLE_DIR/dist"
  AWS_EXE_VERSION="2.0.0dev0"
  new_exe_bundle "$AWS_EXE_VERSION"
  INSTALL_DIR="$BATS_TMPDIR/aws-cli"
  BIN_DIR="$BATS_TMPDIR/bin"
}

teardown() {
  clear_preexisting_bundle
  rm -rf "$INSTALL_DIR"
  rm -rf "$BIN_DIR"
}

new_exe_bundle() {
  aws_exe_version="$1"
  clear_preexisting_bundle
  mkdir -p "$EXE_BUNDLE_DIR"
  mkdir -p "$EXE_DIST_DIR"
  cp "${BATS_TEST_DIRNAME}/../assets/install" "$EXE_BUNDLE_DIR"
  create_exes "$aws_exe_version"
}

clear_preexisting_bundle() {
  [ -d "$EXE_BUNDLE_DIR" ] || rm -rf "$EXE_BUNDLE_DIR"
}

create_exes() {
  aws_exe_version="$1"
  aws_exe="$EXE_DIST_DIR/aws"

  aws_exe_contents="echo \"$(aws_version_output "$aws_exe_version")\""
  echo "$aws_exe_contents" > "$aws_exe"
  chmod +x "$aws_exe"

  mkdir -p "$EXE_DIST_DIR/aws-cli-data"
  echo '{"distribution_source": "exe"}' > "$EXE_DIST_DIR/aws-cli-data/metadata.json"
}

aws_version_output() {
  echo "aws-cli/$1 Python/3.9.11 Darwin/17.7.0 botocore/1.12.48"
}

create_python_installation() {
  python_version_dir="$INSTALL_DIR/v2/2.0.0"
  mkdir -p "$python_version_dir/dist" "$python_version_dir/bin" "$BIN_DIR"
  for exe in aws aws_completer; do
    touch "$python_version_dir/dist/$exe"
    ln -s "../dist/$exe" "$python_version_dir/bin/$exe"
    ln -s "$INSTALL_DIR/v2/current/bin/$exe" "$BIN_DIR/$exe"
  done
  ln -s "$python_version_dir" "$INSTALL_DIR/v2/current"
}

run_install() {
  run "$EXE_BUNDLE_DIR/install" "$@"
}

assert_expected_installation() {
  expected_installed_version="$1"
  expected_current_dir="$INSTALL_DIR/v2/current"
  expected_install_dir="$INSTALL_DIR/v2/$expected_installed_version"

  # Assert that the installation of the installed version is correct
  [ -d "$expected_install_dir" ]
  assert_expected_symlink "$expected_install_dir/bin/aws" "../dist/aws"
  [ "$(ls "$expected_install_dir/bin")" = "aws" ]

  # Assert that current points to the expected installed version
  readlink "$expected_current_dir"
  assert_expected_symlink "$expected_current_dir" "$expected_install_dir"

  assert_expected_symlink "$BIN_DIR/aws" "$expected_current_dir/bin/aws"
  [ ! -L "$BIN_DIR/aws_completer" ]

  [ "$(cat "$expected_install_dir/dist/aws-cli-data/install.json")" = "{
  \"install_dir\": \"$INSTALL_DIR\",
  \"bin_dir\": \"$BIN_DIR\"
}" ]

  # Assert the executable works with the expected output
  [ "$("$BIN_DIR/aws" --version)" = "$(aws_version_output "$expected_installed_version")" ]
}

assert_expected_symlink() {
  expected_symlink="$1"
  expected_target="$2"
  [ -L "$expected_symlink" ]
  [ "$(readlink "$expected_symlink")" = "$expected_target" ]
}

@test "-h prints help" {
  run_install -h
  [[ "$output" = *"USAGE"* ]]
}

@test "--help prints help" {
  run_install -h
  [[ "$output" = *"USAGE"* ]]
}

@test "with unexpected arguments" {
  run_install --unexpected
  [ "$status" -eq 1 ]
  [[ "$output" = *"unexpected argument"* ]]
}

@test "install" {
  run_install --install-dir "$INSTALL_DIR" --bin-dir "$BIN_DIR"
  [ "$status" -eq 0 ]
  [ "${lines[0]}" = "You can now run: $BIN_DIR/aws --version" ]
  assert_expected_installation "$AWS_EXE_VERSION"
}

@test "creates aws-cli-data when the bundle doesn't have it" {
  rm -r "$EXE_DIST_DIR/aws-cli-data"

  run_install -i "$INSTALL_DIR" -b "$BIN_DIR"
  [ "$status" -eq 0 ]
  assert_expected_installation "$AWS_EXE_VERSION"
}

@test "using shorthand parameters" {
  run_install -i "$INSTALL_DIR" -b "$BIN_DIR"
  [ "$status" -eq 0 ]
  [ "${lines[0]}" = "You can now run: $BIN_DIR/aws --version" ]
  assert_expected_installation "$AWS_EXE_VERSION"
}

@test "fails when detects preexisting installation" {
  run_install -i "$INSTALL_DIR" -b "$BIN_DIR"
  [ "$status" -eq 0 ]

  new_exe_bundle "new-version"
  run_install -i "$INSTALL_DIR" -b "$BIN_DIR"
  [ "$status" -eq 1 ]
  [[ "$output" = *"Found preexisting"* ]]
}

@test "--updates updates to new version" {
  run_install -i "$INSTALL_DIR" -b "$BIN_DIR"
  [ "$status" -eq 0 ]

  new_exe_bundle "new-version"
  run_install -i "$INSTALL_DIR" -b "$BIN_DIR" --update
  [ "$status" -eq 0 ]
  assert_expected_installation "new-version"
}

@test "-u updates to new version" {
  run_install -i "$INSTALL_DIR" -b "$BIN_DIR"
  [ "$status" -eq 0 ]

  new_exe_bundle "new-version"
  run_install -i "$INSTALL_DIR" -b "$BIN_DIR" -u
  [ "$status" -eq 0 ]
  assert_expected_installation "new-version"
}

@test "--update skips for same version" {
  run_install -i "$INSTALL_DIR" -b "$BIN_DIR"
  [ "$status" -eq 0 ]

  run_install -i "$INSTALL_DIR" -b "$BIN_DIR" -u
  [ "$status" -eq 0 ]
  [[ "$output" = *"Found same AWS CLI version"* ]]
  assert_expected_installation "$AWS_EXE_VERSION"
}

@test "--update removes the aws_completer symlink of a Python-based installation" {
  create_python_installation

  run_install -i "$INSTALL_DIR" -b "$BIN_DIR" --update
  [ "$status" -eq 0 ]
  assert_expected_installation "$AWS_EXE_VERSION"
}

@test "--update removes the aws_completer symlink when the install dir is spelled differently" {
  create_python_installation

  run_install -i "$INSTALL_DIR/" -b "$BIN_DIR" --update
  [ "$status" -eq 0 ]
  [ ! -L "$BIN_DIR/aws_completer" ]
}

@test "--update keeps an aws_completer that isn't from the installation" {
  create_python_installation
  other_completer="$BATS_TEST_TMPDIR/aws_completer"
  touch "$other_completer"
  ln -sf "$other_completer" "$BIN_DIR/aws_completer"

  run_install -i "$INSTALL_DIR" -b "$BIN_DIR" --update
  [ "$status" -eq 0 ]
  assert_expected_symlink "$BIN_DIR/aws_completer" "$other_completer"
}
