# APT repository: keydous-nj81

This directory is served at
**https://alkaiyali.github.io/keydous-nj81-linux/** (GitHub Pages).

The binary `pool/` directory (the `.deb` itself) lives on the `gh-pages`
branch; on `master` `*.deb` files are gitignored. Regenerate this tree with
`packaging/build-apt-repo.sh` and publish it to `gh-pages`.

Add the repo and install:

```sh
sudo install -Dm644 apt-repo.asc /etc/apt/keyrings/keydous-nj81.asc
echo "deb [signed-by=/etc/apt/keyrings/keydous-nj81.asc] https://alkaiyali.github.io/keydous-nj81-linux/ stable main" \
  | sudo tee /etc/apt/sources.list.d/keydous-nj81.list
sudo apt update
sudo apt install keydous-nj81
```

Or install the `.deb` directly from a GitHub release:

```sh
wget https://github.com/alkaiyali/keydous-nj81-linux/releases/latest/download/keydous-nj81_1.1.0_all.deb
sudo apt install ./keydous-nj81_1.1.0_all.deb
```

Signing key: `apt-repo.asc`
