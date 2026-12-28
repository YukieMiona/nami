// The names of 26.1 that can stand for two blocks. The server is newer than the client, so ViaBackwards shows each new
// block as an old one: `snow_block` is a block of snow or snow bricks. Made from the files `mapping-26.4to26.3`,
// `26.3to26.2` and `26.2to26.1` of github.com/ViaVersion/Mappings (`blockstates`, `blocks` and `materials`), and each
// new block has a target in them. Make the list again when the server or VERSION changes.
export const VERSION = '26.1'
export const SUBSTITUTES = new Set(`
  acacia_slab acacia_stairs amethyst_cluster andesite_slab andesite_stairs birch_button birch_door birch_fence
  birch_fence_gate birch_hanging_sign birch_log birch_planks birch_pressure_plate birch_sapling birch_shelf
  birch_sign birch_slab birch_stairs birch_trapdoor birch_wall_hanging_sign birch_wall_sign blackstone_slab
  blackstone_stairs brick_slab brick_stairs brick_wall bricks cherry_slab cherry_stairs chiseled_copper
  chiseled_polished_blackstone chiseled_sandstone cocoa crimson_roots dark_oak_leaves diorite_slab diorite_stairs
  diorite_wall end_stone end_stone_brick_slab end_stone_brick_stairs end_stone_brick_wall end_stone_bricks
  frosted_ice granite granite_slab granite_stairs granite_wall jungle_leaves mossy_cobblestone_slab
  mossy_cobblestone_stairs oak_leaves oxidized_cut_copper_slab oxidized_cut_copper_stairs packed_ice
  pointed_dripstone polished_diorite polished_diorite_slab polished_diorite_stairs polished_granite
  potted_birch_sapling prismarine_brick_slab prismarine_brick_stairs prismarine_slab prismarine_stairs purpur_slab
  purpur_stairs quartz_bricks quartz_pillar quartz_slab quartz_stairs sandstone sandstone_slab sandstone_stairs
  sandstone_wall smooth_sandstone snow_block spruce_slab spruce_stairs stone_brick_slab stone_brick_stairs
  stone_brick_wall stone_slab stone_stairs stripped_birch_log stripped_birch_wood warped_slab warped_stairs
  yellow_bed
`.trim().split(/\s+/))
